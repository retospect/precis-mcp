"""Tests for ``precis.ingest.add.precis_add``.

End-to-end ingest with a real Postgres (the ``store`` fixture).
The pipeline producers (``extract_paper`` /
``fetch_paper_by_doi`` / ``fetch_paper_by_arxiv``) are stubbed
because Marker, CrossRef, and S2 are heavy / network-bound. The
focus here is the orchestration: pipeline → probe → write_paper
or short-circuit, and the IngestResult shape.

The fast path (``pdf_sha256`` probe before Marker) is exercised
by two tests in :class:`TestPrecisAddIdempotent`:
``test_dedup_via_pdf_sha256`` (re-ingest of the same file) and
``test_fast_path_skips_marker_when_pdf_sha256_known`` (pre-seeded
row, no prior precis_add call). Both assert
``extract_paper.call_count`` so a regression that moves Marker
back before the probe fails loudly.
"""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from psycopg.types.json import Jsonb

from precis.ingest.add import (
    ArxivInput,
    DoiInput,
    IngestResult,
    MarkupInput,
    MarkupTriggerSpent,
    PdfInput,
    _fold_into_named_stub,
    _reconcile_orphan_stub,
    _valid_fold_stub,
    precis_add,
)
from precis.ingest.db_writer import ChunkToWrite, PaperToWrite
from precis.ingest.fetch_sidecar import read_sidecar, write_sidecar
from precis.ingest.markup import MarkupParseError
from precis.store import Store

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _fixture_paper(
    *,
    paper_id: str = "z7q2k4m5",
    cite_key_prefix: str = "smith24",
    doi: str | None = "10.1038/test",
    pdf_sha256: str | None = None,
) -> PaperToWrite:
    return PaperToWrite(
        title="Quantum Error Correction in Practice",
        authors=[{"name": "Smith, John"}],
        year=2024,
        kind="paper",
        provider="crossref",
        set_by="system",
        paper_id=paper_id,
        pub_id=f"doi:{doi}" if doi else None,
        cite_key_prefix=cite_key_prefix,
        doi=doi,
        pdf_sha256=pdf_sha256,
        content_hash=pdf_sha256,
        pdf_storage_path="/tmp/fake.pdf" if pdf_sha256 else None,
        pdf_page_count=1 if pdf_sha256 else None,
        pdf_size_bytes=100 if pdf_sha256 else None,
        chunks=[
            ChunkToWrite(
                ord=-1,
                chunk_kind="card_combined",
                text="Quantum Error Correction in Practice\nSmith, John",
            ),
            ChunkToWrite(
                ord=0,
                chunk_kind="paragraph",
                text="Surface codes are…",
                page_first=1,
                page_last=1,
            ),
        ],
    )


# ---------------------------------------------------------------------------
# precis_add — DOI input, fresh DB
# ---------------------------------------------------------------------------


class TestPrecisAddFresh:
    def test_doi_input_writes_full_set(self, store):
        paper = _fixture_paper()
        with patch(
            "precis.ingest.pipeline.fetch_paper_by_doi",
            return_value=paper,
        ):
            result = precis_add(DoiInput(doi="10.1038/test"), store=store)

        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.cite_key == "smith24"
        assert result.identifiers["doi"] == "10.1038/test"
        assert result.chunks_written == 2

        # Sanity: row count via direct SQL.
        with store.pool.connection() as conn:
            ref_count = conn.execute(
                "SELECT count(*) FROM refs WHERE ref_id = %s",
                (result.ref_id,),
            ).fetchone()
            chunk_count = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id = %s",
                (result.ref_id,),
            ).fetchone()
        assert ref_count is not None and ref_count[0] == 1
        assert chunk_count is not None and chunk_count[0] == 2

    def test_arxiv_input_dispatches_to_s2(self, store):
        paper = _fixture_paper(
            paper_id="aabbccdd",
            cite_key_prefix="wei24",
            doi=None,
        )
        # We mutate to give it an arxiv_id so probe_existing has
        # something distinguishing if a future ingest comes through DOI.
        paper_with_arxiv = PaperToWrite(
            **{**paper.__dict__, "arxiv_id": "2401.99999", "provider": "s2"},
        )
        with patch(
            "precis.ingest.pipeline.fetch_paper_by_arxiv",
            return_value=paper_with_arxiv,
        ) as m:
            result = precis_add(ArxivInput(arxiv_id="2401.99999"), store=store)

        assert m.call_count == 1
        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.identifiers["arxiv"] == "2401.99999"

    def test_pdf_input_dispatches_to_extract_paper(self, store, tmp_path: Path):
        pdf = tmp_path / "fake.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        paper = _fixture_paper(pdf_sha256="a" * 64)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper) as m:
            result = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert m.call_count == 1
        # extract_paper got the resolved path.
        called_pdf = m.call_args[0][0]
        assert called_pdf == pdf
        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.identifiers["pdf_sha256"] == "a" * 64

    def test_pdf_input_threads_marker_fallback_meta_into_result(
        self, store, tmp_path: Path
    ):
        """gr236139: ``PaperToWrite.meta`` fallback flags set by
        ``extract_paper`` must surface on the returned ``IngestResult``
        so the watcher can alert / route without re-deriving them."""
        pdf = tmp_path / "scanned.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        paper = _fixture_paper(pdf_sha256="c" * 64)
        paper = PaperToWrite(
            **{
                **paper.__dict__,
                "meta": {
                    **paper.meta,
                    "extract_used_fallback": True,
                    "extract_fallback_empty": True,
                },
            }
        )
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert isinstance(result, IngestResult)
        assert result.used_marker_fallback is True
        assert result.fallback_empty_body is True

    def test_pdf_input_defaults_fallback_flags_false(self, store, tmp_path: Path):
        pdf = tmp_path / "clean.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        paper = _fixture_paper(pdf_sha256="d" * 64)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert result is not None
        assert result.used_marker_fallback is False
        assert result.fallback_empty_body is False

    def test_unsupported_input_type_raises(self, store):
        # Pass a raw string — not one of the tagged-union variants.
        with pytest.raises(TypeError):
            precis_add(cast(Any, "not-a-tagged-union"), store=store)


# ---------------------------------------------------------------------------
# precis_add — idempotency
# ---------------------------------------------------------------------------


class TestPrecisAddIdempotent:
    def test_second_call_short_circuits(self, store):
        paper = _fixture_paper()
        with patch(
            "precis.ingest.pipeline.fetch_paper_by_doi",
            return_value=paper,
        ):
            r1 = precis_add(DoiInput(doi="10.1038/test"), store=store)
            r2 = precis_add(DoiInput(doi="10.1038/test"), store=store)

        assert isinstance(r1, IngestResult)
        assert isinstance(r2, IngestResult)
        assert r1.inserted is True
        assert r1.chunks_written == 2

        assert r2.inserted is False
        assert r2.ref_id == r1.ref_id  # same ref
        assert r2.chunks_written == 0  # no rewrite
        assert r2.cite_key == r1.cite_key

    def test_dedup_via_pdf_sha256(self, store, tmp_path: Path):
        """Re-ingesting the same PDF must hit the existing ref via
        ``pdf_sha256`` *before* Marker runs.

        The fixture's ``pdf_sha256`` is the actual hash of the bytes
        on disk so the fast-path probe in ``precis_add`` finds the
        row written by the first call; the second call therefore
        short-circuits without invoking ``extract_paper``.
        """
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        sha = hashlib.sha256(b"%PDF-1.4").hexdigest()

        first = _fixture_paper(
            paper_id="firstpid",
            cite_key_prefix="kim24",
            doi="10.1/first",
            pdf_sha256=sha,
        )

        with patch("precis.ingest.pipeline.extract_paper", return_value=first) as m:
            r1 = precis_add(PdfInput(pdf_path=pdf), store=store)
            r2 = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert isinstance(r1, IngestResult)
        assert isinstance(r2, IngestResult)
        assert r1.inserted is True
        assert r2.inserted is False
        assert r2.ref_id == r1.ref_id  # pdf_sha256 hit
        # Marker ran exactly once — the second call short-circuits at
        # the pre-Marker probe. Guards against accidentally moving
        # extraction back before the dedup check.
        assert m.call_count == 1

    def test_fast_path_skips_marker_when_pdf_sha256_known(
        self, store: Store, tmp_path: Path
    ) -> None:
        """If the PDF's ``pdf_sha256`` is already in ``ref_identifiers``,
        ``precis_add(PdfInput)`` must return ``inserted=False`` without
        invoking ``extract_paper`` at all.

        Stronger than ``test_dedup_via_pdf_sha256``: no prior
        ``precis_add`` call — the row is seeded directly via SQL so a
        regression that moves the probe behind Marker still produces
        ``inserted=False`` (via the slow path) but fails ``call_count
        == 0``.
        """
        pdf = tmp_path / "seeded.pdf"
        pdf.write_bytes(b"%PDF-1.4 seeded")
        sha = hashlib.sha256(b"%PDF-1.4 seeded").hexdigest()

        # Seed a minimal ref with the pdf_sha256 identifier AND a body
        # chunk — gr510690: a sha-only (bodiless) ref is a *fillable*
        # stub, not a duplicate, so the fast path only short-circuits on
        # a ref that already carries extracted text.
        with store.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO refs (kind, set_by, title) "
                "VALUES ('paper', 'system', 'seeded') "
                "RETURNING ref_id"
            ).fetchone()
            assert row is not None
            seeded_ref_id = row[0]
            conn.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
                "VALUES (%s, %s, %s)",
                ("pdf_sha256", sha, seeded_ref_id),
            )
            conn.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, created_at) "
                "VALUES ('cite_key', 'seed24', %s, '2026-06-25T10:00:00Z'), "
                "('cite_key', 'zed24', %s, '2026-06-25T10:00:00Z'), "
                "('cite_key', 'alpha2024wrong', %s, '2026-06-27T10:00:00Z')",
                (seeded_ref_id, seeded_ref_id, seeded_ref_id),
            )
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
                "VALUES (%s, 0, 'paragraph', 'seeded body', '{}'::jsonb)",
                (seeded_ref_id,),
            )
            conn.commit()

        with patch("precis.ingest.pipeline.extract_paper") as m:
            result = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert m.call_count == 0  # Marker never invoked
        assert isinstance(result, IngestResult)
        assert result.inserted is False
        assert result.ref_id == seeded_ref_id
        assert result.cite_key == result.identifiers["cite_key"] == "seed24"
        assert result.pdf_sha256 == sha
        assert result.chunks_written == 0


class TestFastPathBodilessFill:
    """gr510690: a ``pdf_sha256`` hit on a ref with no body chunks is a
    fill, not a duplicate — the upload re-extracts and populates the ref
    instead of short-circuiting to ``inserted=False``."""

    @staticmethod
    def _seed_bodiless_sha_ref(store, sha: str, slug: str = "fillme24"):
        """A ref that holds ``sha`` but has zero ``ord >= 0`` chunks —
        the state a zero-body ingest leaves behind."""
        ref = store.insert_ref(kind="paper", slug=slug, title="Bodiless")
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
                "size_bytes, storage_path) VALUES (%s, %s, 1, 10, '/tmp/old.pdf')",
                (sha, sha),
            )
            conn.execute(
                "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s",
                (sha, ref.id),
            )
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'pdf_sha256', %s, 'manual')",
                (ref.id, sha),
            )
            conn.commit()
        return ref

    def test_sha_hit_on_bodiless_ref_reruns_extraction(self, store, tmp_path: Path):
        """Byte-identical re-upload of a bodiless ref's file: the fast
        path must NOT short-circuit — extraction runs and fills it."""
        raw = b"%PDF-1.4 bodiless-fill"
        pdf = tmp_path / "fill.pdf"
        pdf.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        ref = self._seed_bodiless_sha_ref(store, sha)

        paper = _fixture_paper(paper_id="fillpid", doi=None, pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper) as m:
            result = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert m.call_count == 1  # extraction ran — no short-circuit
        assert isinstance(result, IngestResult)
        assert result.inserted is False  # the ref pre-existed
        assert result.ref_id == ref.id
        assert result.ref_has_body is True
        assert result.body_chunks_written == 1
        with store.pool.connection() as conn:
            body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (ref.id,),
            ).fetchone()[0]
        assert body == 1

    def test_doi_hit_on_bodiless_ref_fills_and_repoints_sha(
        self, store, tmp_path: Path
    ):
        """A *different-bytes* upload whose DOI matches a bodiless ref
        fills it AND becomes the canonical PDF — the stored sha only ever
        produced an empty extraction."""
        old_sha = hashlib.sha256(b"%PDF-1.4 old-preview").hexdigest()
        ref = self._seed_bodiless_sha_ref(store, old_sha, slug="fillme25")
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', '10.1/fill-doi', 'manual')",
                (ref.id,),
            )
            conn.commit()

        raw = b"%PDF-1.4 new-fulltext"
        pdf = tmp_path / "new.pdf"
        pdf.write_bytes(raw)
        new_sha = hashlib.sha256(raw).hexdigest()
        paper = _fixture_paper(
            paper_id="fillpid2", doi="10.1/fill-doi", pdf_sha256=new_sha
        )
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert isinstance(result, IngestResult)
        assert result.inserted is False
        assert result.ref_id == ref.id
        assert result.body_chunks_written == 1
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT pdf_sha256 FROM refs WHERE ref_id=%s", (ref.id,)
            ).fetchone()
            body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (ref.id,),
            ).fetchone()[0]
        assert body == 1
        assert row[0] == new_sha  # canonical re-pointed to the body source

    def test_sha_hit_on_bodiless_ref_still_empty_stays_bodiless(
        self, store, tmp_path: Path
    ):
        """A re-extraction that again yields no body lands no chunks —
        the ref reports ``ref_has_body=False`` so the watcher routes to
        errors/ instead of calling it a duplicate."""
        raw = b"%PDF-1.4 bodiless-again"
        pdf = tmp_path / "again.pdf"
        pdf.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        ref = self._seed_bodiless_sha_ref(store, sha, slug="fillme26")

        paper = _fixture_paper(paper_id="fillpid3", doi=None, pdf_sha256=sha)
        paper = dataclasses.replace(
            paper, chunks=[c for c in paper.chunks if c.ord < 0]
        )
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)

        assert isinstance(result, IngestResult)
        assert result.ref_id == ref.id
        assert result.ref_has_body is False
        assert result.body_chunks_written == 0
        with store.pool.connection() as conn:
            body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (ref.id,),
            ).fetchone()[0]
        assert body == 0


class TestDoiCaseCanonicalization:
    """Cross-route dedup must survive publisher DOI-case inconsistency.

    DOIs are case-insensitive (DOI Handbook §2.4). ``make_paper_id``
    already lowercases, but the ``ref_identifiers`` doi *alias* row used
    by ``probe_existing`` must also be canonical — otherwise a paper
    ingested via arXiv/S2 (which hand back the raw publisher casing) and
    the same paper later ingested via its DOI write two differently-cased
    rows and the idempotency probe misses, spawning a duplicate ref.
    """

    def test_alias_row_is_lowercased_on_write(self, store):
        # S2 hands back the published DOI in uppercase on an arXiv ingest.
        base = _fixture_paper(
            paper_id="arxiv:2401.12345", cite_key_prefix="wei24", doi="10.1038/UPPER"
        )
        arxiv_paper = PaperToWrite(
            **{
                **base.__dict__,
                "arxiv_id": "2401.12345",
                "provider": "s2",
                "pub_id": "doi:10.1038/upper",
            }
        )
        with patch(
            "precis.ingest.pipeline.fetch_paper_by_arxiv",
            return_value=arxiv_paper,
        ):
            r1 = precis_add(ArxivInput(arxiv_id="2401.12345"), store=store)

        assert isinstance(r1, IngestResult)
        assert r1.inserted is True
        # The stored alias must be the canonical lowercase form.
        assert r1.identifiers["doi"] == "10.1038/upper"
        with store.pool.connection() as conn:
            stored = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE id_kind = 'doi' AND ref_id = %s",
                (r1.ref_id,),
            ).fetchone()
        assert stored is not None and stored[0] == "10.1038/upper"

    def test_doi_ingest_dedups_onto_arxiv_ingested_paper(self, store):
        # 1) arXiv route writes the paper with an uppercase DOI from S2.
        base = _fixture_paper(
            paper_id="arxiv:2402.55555", cite_key_prefix="ng24", doi="10.1038/MixedCase"
        )
        arxiv_paper = PaperToWrite(
            **{
                **base.__dict__,
                "arxiv_id": "2402.55555",
                "provider": "s2",
                "pub_id": "doi:10.1038/mixedcase",
            }
        )
        with patch(
            "precis.ingest.pipeline.fetch_paper_by_arxiv",
            return_value=arxiv_paper,
        ):
            r1 = precis_add(ArxivInput(arxiv_id="2402.55555"), store=store)
        assert isinstance(r1, IngestResult)

        # 2) Same paper arrives later via its DOI (lowercase). It must
        # collapse onto the existing ref, not spawn a duplicate.
        doi_paper = _fixture_paper(
            paper_id="doi:10.1038/mixedcase",
            cite_key_prefix="ng24",
            doi="10.1038/mixedcase",
        )
        with patch(
            "precis.ingest.pipeline.fetch_paper_by_doi",
            return_value=doi_paper,
        ):
            r2 = precis_add(DoiInput(doi="10.1038/mixedcase"), store=store)

        assert isinstance(r2, IngestResult)
        assert r1.inserted is True
        assert r2.inserted is False
        assert r2.ref_id == r1.ref_id

        # Exactly one ref carries this DOI.
        with store.pool.connection() as conn:
            n = conn.execute(
                "SELECT count(*) FROM ref_identifiers "
                "WHERE id_kind = 'doi' AND id_value = '10.1038/mixedcase'"
            ).fetchone()
        assert n is not None and n[0] == 1


# ---------------------------------------------------------------------------
# Pipeline failure surfaces cleanly
# ---------------------------------------------------------------------------


class TestPrecisAddErrors:
    def test_missing_pdf_is_silent_noop(self, store, tmp_path: Path):
        """A missing PDF returns ``None`` rather than raising — the
        watcher path enqueues files and the file may disappear before
        the worker picks them up; treating it as a no-op avoids
        loud failures in that race. CLI / API callers that want a
        loud miss should ``Path.exists()``-gate before calling.
        """
        result = precis_add(PdfInput(pdf_path=tmp_path / "missing.pdf"), store=store)
        assert result is None

    def test_doi_lookup_miss_raises(self, store):
        with patch(
            "precis.ingest.pipeline.fetch_paper_by_doi",
            side_effect=ValueError("CrossRef miss"),
        ):
            with pytest.raises(ValueError, match="CrossRef miss"):
                precis_add(DoiInput(doi="10.1/none"), store=store)

        # Failed pipeline must not leave any ref behind.
        with store.pool.connection() as conn:
            count = conn.execute("SELECT count(*) FROM refs").fetchone()
        assert count is not None and count[0] == 0


class TestReconcileOrphanStub:
    """`_reconcile_orphan_stub` folds a content-duplicate fetch stub
    (named after its cite_key by the OA fetcher) into the survivor ref
    a dedup hit landed on, so the stub stops re-qualifying for fetch."""

    def test_folds_orphan_stub_into_survivor(self, store):
        # Survivor: already-ingested paper (its own cite_key, no DOI/arXiv).
        survivor = store.insert_ref(
            kind="paper", slug="lee24b", title="Atomic evolution of hydrogen"
        )
        # Orphan stub: same paper, minted by chase with an arXiv id under a
        # DIFFERENT cite_key — the name the fetcher gives the downloaded PDF.
        stub = store.insert_ref(
            kind="paper", slug="atomic24", title="Atomic evolution (stub)"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'arxiv', '2404.02416', 'manual')",
                (stub.id,),
            )
            conn.commit()

        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="atomic24",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

        with store.pool.connection() as conn:
            arxiv_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='arxiv' AND id_value='2404.02416'"
            ).fetchone()
            stub_row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' FROM refs WHERE ref_id=%s",
                (stub.id,),
            ).fetchone()
            link = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id=%s AND dst_ref_id=%s "
                "AND relation='supersedes'",
                (survivor.id, stub.id),
            ).fetchone()
        # arXiv id moved onto the survivor → future probe_existing dedups it.
        assert arxiv_owner is not None and arxiv_owner[0] == survivor.id
        # stub soft-deleted with provenance back to the survivor.
        assert stub_row is not None and stub_row[0] is not None
        assert stub_row[1] == str(survivor.id)
        # supersedes edge recorded for audit.
        assert link is not None

    def test_folded_stub_alias_returns_on_restore(self, store):
        """The stub's ``cite_key_alias`` redirects fold onto the
        survivor and are recorded on the stub
        (``meta.rehomed_cite_key_aliases``); restoring the stub puts
        them back AS aliases instead of leaving them claiming the
        survivor."""
        survivor = store.insert_ref(
            kind="paper", slug="lee24d", title="Atomic evolution of hydrogen"
        )
        stub = store.insert_ref(
            kind="paper", slug="atomic24c", title="Atomic evolution (stub)"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'cite_key_alias', 'atomicstub24old', 'manual')",
                (stub.id,),
            )
            conn.commit()

        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="atomic24c",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id
        # The redirect moved to the survivor and the move is on record.
        assert (
            store.find_ref_by_identifier("cite_key_alias", "atomicstub24old")
            == survivor.id
        )
        stub_meta = dict(
            store.fetch_refs_by_ids([stub.id], include_deleted=True)[stub.id].meta or {}
        )
        assert stub_meta["rehomed_cite_key_aliases"] == ["atomicstub24old"]

        assert store.restore_superseded_ref(stub.id) is True
        # Back on the stub as its own redirect; the marker is cleared.
        assert (
            store.find_ref_by_identifier("cite_key_alias", "atomicstub24old") == stub.id
        )
        assert store.find_ref_by_identifier("cite_key", "atomicstub24old") is None
        stub_meta = dict(
            store.fetch_refs_by_ids([stub.id], include_deleted=True)[stub.id].meta or {}
        )
        assert "rehomed_cite_key_aliases" not in stub_meta
        assert "superseded_by" not in stub_meta

    def test_orphan_stub_fold_rejects_title_mismatch(self, store, caplog):
        """gr264748 (pa42497 -> pa42939): a stub named by handle whose title
        shares nothing with the PDF's ref/body is left live."""
        survivor = store.insert_ref(
            kind="paper", slug="stannyne24", title="Stannynes from tin hydrides"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', %s)",
                (survivor.id, "Organotin hydride addition to alkynes."),
            )
            conn.commit()
        stub = store.insert_ref(
            kind="paper", slug="graphene24", title="Metal graphene nanotube networks"
        )
        with store.pool.connection() as conn:
            with caplog.at_level("WARNING", logger="precis.ingest.add"):
                merged = _fold_into_named_stub(
                    store,
                    matched_ref_id=survivor.id,
                    file_stem=f"pa{stub.id}",
                    pdf_path=Path(f"pa{stub.id}.pdf"),  # unreadable: identity passes
                    conn=conn,
                )
            conn.commit()
            retired = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()[0]
        assert merged == survivor.id  # refused: nothing merged
        assert retired is None
        assert any("not folding twin" in r.message for r in caplog.records)

    def test_noop_when_no_matching_stub(self, store):
        survivor = store.insert_ref(kind="paper", slug="solo24", title="No twin")
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="nonexistent99",
                conn=conn,
            )
            conn.commit()
        assert merged is None

    def test_does_not_fold_survivor_into_itself(self, store):
        # Filename cite_key belongs to the survivor (normal in-place stub
        # upgrade) — nothing to reconcile, no self-merge.
        survivor = store.insert_ref(kind="paper", slug="self24", title="Self")
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="self24",
                conn=conn,
            )
            conn.commit()
        assert merged is None

    def test_ignores_live_draft_sharing_the_cite_key(self, store, caplog):
        """Prod incident 2026-09-27 (ref 348633): a ``draft``'s slug is
        stored as an ``id_kind='cite_key'`` identifier just like a paper's,
        and a draft never carries a ``pdf_sha256``. Ingesting the draft's
        own exported PDF (``<slug>.pdf``) must never match it here and
        retire it — the guard is ``kind='paper'`` AND no live body chunks,
        and this draft is neither."""
        draft = store.insert_ref(
            kind="draft", slug="mydraft26", title="My Draft With A Body"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', %s)",
                (draft.id, "body text of the draft"),
            )
            conn.commit()

        survivor = store.insert_ref(
            kind="paper", slug="newpaper26", title="New Paper Of The Same Name"
        )
        with store.pool.connection() as conn:
            with caplog.at_level("WARNING", logger="precis.ingest.add"):
                merged = _reconcile_orphan_stub(
                    store,
                    survivor_ref_id=survivor.id,
                    file_stem="mydraft26",
                    conn=conn,
                )
            conn.commit()
        assert merged is None

        with store.pool.connection() as conn:
            draft_row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' FROM refs WHERE ref_id=%s",
                (draft.id,),
            ).fetchone()
            link = conn.execute(
                "SELECT 1 FROM links WHERE dst_ref_id=%s AND relation='supersedes'",
                (draft.id,),
            ).fetchone()
            nchunks = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (draft.id,),
            ).fetchone()[0]
        # Draft survives untouched: not retired, no supersede stamp/link,
        # body chunks intact.
        assert draft_row is not None
        assert draft_row[0] is None
        assert draft_row[1] is None
        assert link is None
        assert nchunks == 1
        # The near-miss is visible at WARNING, naming the ref and its kind.
        assert any(
            f"ref_id={draft.id}" in r.message and "kind=draft" in r.message
            for r in caplog.records
        )

    def test_ignores_paper_stub_that_carries_body_chunks(self, store):
        """A paper-kind cite_key match that already has ingested body
        chunks is not an orphan *metadata-only* stub — never collapse it,
        even though it satisfies the ``kind='paper'`` half of the guard."""
        held = store.insert_ref(kind="paper", slug="held26", title="Already Has A Body")
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', %s)",
                (held.id, "body text"),
            )
            conn.commit()

        survivor = store.insert_ref(kind="paper", slug="newpaper27", title="New")
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="held26",
                conn=conn,
            )
            conn.commit()
        assert merged is None

        with store.pool.connection() as conn:
            held_row = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id=%s", (held.id,)
            ).fetchone()
        assert held_row is not None and held_row[0] is None

    def test_fold_respects_survivors_dropped_identifier(self, store):
        """gr517591: the survivor dropped a DOI at the ``drop_identifier``
        door; a stub still carrying it must fold WITHOUT that value
        riding across — the suppression is the survivor's, not the
        stub's."""
        survivor = store.insert_ref(
            kind="paper", slug="lee24c", title="Atomic evolution of hydrogen"
        )
        store.set_ref_identifier(survivor.id, "doi", "10.9/dropped", source="test")
        store.drop_ref_identifier(survivor.id, "doi", "10.9/dropped")
        stub = store.insert_ref(
            kind="paper", slug="atomic24b", title="Atomic evolution (stub)"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', '10.9/dropped', 'manual'), "
                "(%s, 'arxiv', '2404.02417', 'manual')",
                (stub.id, stub.id),
            )
            conn.commit()

        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="atomic24b",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

        with store.pool.connection() as conn:
            doi_rows = conn.execute(
                "SELECT ref_id, id_value FROM ref_identifiers WHERE id_kind = 'doi'"
            ).fetchall()
            arxiv_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='arxiv' AND id_value='2404.02417'"
            ).fetchone()
            mark = conn.execute(
                "SELECT meta->'dropped_identifiers' FROM refs WHERE ref_id=%s",
                (survivor.id,),
            ).fetchone()
        # The suppressed DOI stayed dropped — on neither ref — while the
        # stub's other identifiers folded as usual.
        assert list(doi_rows) == []
        assert arxiv_owner is not None and arxiv_owner[0] == survivor.id
        assert mark is not None and set(mark[0]["doi"]) == {"10.9/dropped"}


class TestStubIdentityGate:
    """gr512169: a *series sibling's* PDF must not reconcile into a DOI stub.

    The token-overlap corroboration can't tell '…: I.' from '…: II.' —
    series siblings share every distinctive token and often most of the
    author list. Before a fetched PDF takes a stub's identifiers, the
    identity gate requires series-part markers to agree and the first
    authors to match; on a mismatch the fetched ref is quarantined
    (``paper-stub-identity-review`` tag + ``stub_reconcile_refused``
    event + review todo) and the stub keeps its identifiers, live.
    """

    # The gripe's shape, synthetic strings: a Part I DOI stub vs the
    # Part II PDF minted as a fresh ref under the stub's cite_key name.
    PART_I = (
        "Methane abatement in synthetic grazing systems: I. A review of enteric options"
    )
    PART_II = (
        "Methane abatement in synthetic grazing systems: II. "
        "A review of manure management"
    )

    def _doi_stub(self, store, slug: str, title: str, authors=None, doi=None):
        stub = store.insert_ref(kind="paper", slug=slug, title=title, authors=authors)
        if doi is not None:
            with store.pool.connection() as conn:
                conn.execute(
                    "INSERT INTO ref_identifiers "
                    "(ref_id, id_kind, id_value, source) "
                    "VALUES (%s, 'doi', %s, 'manual')",
                    (stub.id, doi),
                )
                conn.commit()
        return stub

    def test_series_sibling_not_reconciled(self, store):
        """The incident shape: Part II's PDF mints a new ref; folding the
        Part I stub into it hands Part I's DOI to the sibling."""
        stub = self._doi_stub(
            store,
            "special13",
            self.PART_I,
            authors=[{"name": "Alvarez, Maria"}, {"name": "Becker, Tom"}],
            doi="10.1234/series-i",
        )
        # The Part II ref the fetched PDF minted — overlapping author
        # list, different first author, different part marker.
        survivor = store.insert_ref(
            kind="paper",
            slug="becker13",
            title=self.PART_II,
            authors=[{"name": "Becker, Tom"}, {"name": "Alvarez, Maria"}],
        )

        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="special13",
                conn=conn,
            )
            conn.commit()
        assert merged is None

        with store.pool.connection() as conn:
            stub_row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' FROM refs WHERE ref_id=%s",
                (stub.id,),
            ).fetchone()
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.1234/series-i'",
            ).fetchone()
            event = conn.execute(
                "SELECT payload->>'reason' FROM ref_events "
                "WHERE ref_id=%s AND event='stub_reconcile_refused'",
                (survivor.id,),
            ).fetchone()
            link = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id=%s AND dst_ref_id=%s "
                "AND relation='supersedes'",
                (survivor.id, stub.id),
            ).fetchone()
            tag = conn.execute(
                "SELECT 1 FROM ref_tags rt JOIN tags tg USING (tag_id) "
                "WHERE rt.ref_id=%s AND tg.value='paper-stub-identity-review'",
                (survivor.id,),
            ).fetchone()
            todo = conn.execute(
                "SELECT 1 FROM refs WHERE kind='todo' AND retired_at IS NULL "
                "AND meta->>'source'='ingest:stub-reconcile-review:batch' "
                "AND (meta->'review_rows') ? %s",
                (f"{stub.id}:{survivor.id}",),
            ).fetchone()
        # Stub untouched: live, keeps its DOI, no supersede edge.
        assert stub_row is not None and stub_row[0] is None
        assert stub_row[1] is None
        assert doi_owner is not None and doi_owner[0] == stub.id
        assert link is None
        # Quarantined: journalled on the survivor, tagged, review todo.
        assert event is not None and event[0] == "series-marker-mismatch"
        assert tag is not None
        assert todo is not None

    def test_first_author_mismatch_not_reconciled(self, store, caplog):
        """Same title, different first author: the fetched PDF is not the
        stub's paper even with no series marker to separate them."""
        stub = self._doi_stub(
            store,
            "zebra26",
            "Zebra finch neuroplasticity in changing climates",
            authors=[{"name": "Alvarez, Maria"}],
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="zebraheld",
            title="Zebra finch neuroplasticity in changing climates",
            authors=[{"name": "Becker, Tom"}],
        )

        with store.pool.connection() as conn:
            with caplog.at_level("WARNING", logger="precis.ingest.add"):
                merged = _reconcile_orphan_stub(
                    store,
                    survivor_ref_id=survivor.id,
                    file_stem="zebra26",
                    conn=conn,
                )
            conn.commit()
        assert merged is None

        with store.pool.connection() as conn:
            stub_row = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()
            event = conn.execute(
                "SELECT payload->>'reason' FROM ref_events "
                "WHERE ref_id=%s AND event='stub_reconcile_refused'",
                (survivor.id,),
            ).fetchone()
        assert stub_row is not None and stub_row[0] is None
        assert event is not None and event[0] == "author-mismatch"

    def test_stub_without_authors_reconciles(self, store):
        """gr574291: a stub carrying no byline is *unknown* author
        evidence, not a mismatch — the title corroboration decides."""
        stub = self._doi_stub(
            store,
            "noauth26",
            "Zebra finch neuroplasticity in changing climates",
            doi="10.1234/noauth26",
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="noauthhld",
            title="Zebra finch neuroplasticity in changing climates",
            authors=[{"name": "Alvarez, Maria"}],
        )
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="noauth26",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

    def test_placeholder_author_reconciles(self, store):
        """gr574291: an ``Anonymous`` byline slot is no person evidence —
        it must not read as a different first author."""
        stub = self._doi_stub(
            store,
            "anony26",
            "Zebra finch neuroplasticity in changing climates",
            authors=[{"name": "Anonymous"}],
            doi="10.1234/anony26",
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="anonyhld",
            title="Zebra finch neuroplasticity in changing climates",
            authors=[{"name": "Alvarez, Maria"}],
        )
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="anony26",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

    def test_author_name_format_variants_reconcile(self, store):
        """gr574291's pa487111/pa573636 shape: the same five authors in a
        different string format (``chenyu zhang`` vs ``Chen-Yu Zhang``)
        are the same people — not an author-mismatch."""
        stub = self._doi_stub(
            store,
            "zhang26",
            "Zebra finch neuroplasticity in changing climates",
            authors=[
                {"name": "chenyu zhang"},
                {"name": "Zhifeng Liu"},
            ],
            doi="10.1234/zhang26",
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="zhanghld",
            title="Zebra finch neuroplasticity in changing climates",
            authors=[
                {"family": "Zhang", "given": "Chen-Yu"},
                {"family": "Liu", "given": "Zhi-Feng"},
            ],
        )
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="zhang26",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

    def test_affiliation_glued_surname_reconciles(self, store):
        """gr813485: PDF text extraction glues the byline's superscript
        affiliation letters onto the family names (``Liqi Wanga``,
        ``Xuhe Gonga``); the stub's clean registry byline is the same
        people — not an author-mismatch."""
        stub = self._doi_stub(
            store,
            "wang26",
            "Zebra finch neuroplasticity in changing climates",
            authors=[
                {"family": "Wang", "given": "Liqi"},
                {"family": "Gong", "given": "Xuhe"},
            ],
            doi="10.1234/wang26",
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="wanghld",
            title="Zebra finch neuroplasticity in changing climates",
            authors=[{"name": "Liqi Wanga"}, {"name": "Xuhe Gonga"}],
        )
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="wang26",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

    def test_family_first_name_order_reconciles(self, store):
        """A registry's ``Zhang Chenyu`` (family-first, no comma) is the
        same person as ``{"family": "Zhang", "given": "Chen-Yu"}``."""
        stub = self._doi_stub(
            store,
            "order26",
            "Zebra finch neuroplasticity in changing climates",
            authors=[{"name": "Zhang Chenyu"}],
            doi="10.1234/order26",
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="orderhld",
            title="Zebra finch neuroplasticity in changing climates",
            authors=[{"family": "Zhang", "given": "Chen-Yu"}],
        )
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="order26",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

    def test_collective_led_byline_reconciles(self, store):
        """A consortium heading the stub's byline is no person evidence —
        the first *person* author decides."""
        stub = self._doi_stub(
            store,
            "consort26",
            "Zebra finch neuroplasticity in changing climates",
            authors=[
                {"name": "The Zebra Finch Consortium"},
                {"name": "Alvarez, Maria"},
            ],
            doi="10.1234/consort26",
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="consorthld",
            title="Zebra finch neuroplasticity in changing climates",
            authors=[{"family": "Alvarez", "given": "Maria"}],
        )
        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="consort26",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

    def test_titleless_stub_corroborated_by_abstract(self, store):
        """gr574291's pa485604 shape: a ``(no title)`` stub corroborates
        on its stored registry abstract against the survivor's body."""
        stub = self._doi_stub(
            store,
            "titleless26",
            "(no title)",
            doi="10.1234/titleless26",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
                (
                    Jsonb(
                        {
                            "abstract": (
                                "Semiconductor quantum dots have emerged "
                                "as a premier solid-state platform for "
                                "photonic quantum technologies."
                            )
                        }
                    ),
                    stub.id,
                ),
            )
            conn.commit()
        survivor = store.insert_ref(
            kind="paper",
            slug="titlelesshld",
            title="Colloidal quantum dot photonics revisited",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', %s)",
                (
                    survivor.id,
                    "Semiconductor quantum dots (QDs) have emerged as a "
                    "premier solid-state platform for photonic quantum "
                    "technologies.",
                ),
            )
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="titleless26",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

    def test_titleless_stub_unrelated_abstract_not_reconciled(self, store):
        """A title-less stub whose abstract shares nothing with the
        survivor's body is still refused at the corroboration gate."""
        stub = self._doi_stub(
            store,
            "titleless27",
            "(no title)",
            doi="10.1234/titleless27",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
                (
                    Jsonb(
                        {
                            "abstract": (
                                "Enteric methane mitigation in grazing "
                                "ruminants remains unresolved."
                            )
                        }
                    ),
                    stub.id,
                ),
            )
            conn.commit()
        survivor = store.insert_ref(
            kind="paper",
            slug="titlelesshld2",
            title="Colloidal quantum dot photonics revisited",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', %s)",
                (
                    survivor.id,
                    "Semiconductor quantum dots (QDs) have emerged as a "
                    "premier solid-state platform for photonic quantum "
                    "technologies.",
                ),
            )
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="titleless27",
                conn=conn,
            )
            conn.commit()
        assert merged is None
        with store.pool.connection() as conn:
            retired = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id = %s", (stub.id,)
            ).fetchone()
        assert retired is not None and retired[0] is None

    def test_titleless_stub_same_field_abstract_not_reconciled(self, store):
        """td575118 review: a title-less, author-less stub must not fold on
        field vocabulary alone — the abstract shares ``quantum``/``dots``/
        ``semiconductor``/``photonic``/``platform`` with the survivor's
        body, but under half its distinctive tokens is a neighbour, not
        the same paper."""
        stub = self._doi_stub(
            store,
            "titleless28",
            "(no title)",
            doi="10.1234/titleless28",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
                (
                    Jsonb(
                        {
                            "abstract": (
                                "Semiconductor quantum dots and perovskite "
                                "nanocrystal emitters compared as a photonic "
                                "platform for display applications with "
                                "tunable bandgap and narrow emission "
                                "linewidths."
                            )
                        }
                    ),
                    stub.id,
                ),
            )
            conn.commit()
        survivor = store.insert_ref(
            kind="paper",
            slug="titlelesshld3",
            title="Colloidal quantum dot photonics revisited",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', %s)",
                (
                    survivor.id,
                    "Semiconductor quantum dots (QDs) have emerged as a "
                    "premier solid-state platform for photonic quantum "
                    "technologies.",
                ),
            )
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="titleless28",
                conn=conn,
            )
            conn.commit()
        assert merged is None
        with store.pool.connection() as conn:
            retired = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id = %s", (stub.id,)
            ).fetchone()
        assert retired is not None and retired[0] is None

    def test_minor_title_variant_still_reconciles(self, store):
        """The same paper, extracted with a case/punctuation-variant
        title, still folds its stub in."""
        stub = self._doi_stub(
            store,
            "zebra27",
            "Zebra finch neuroplasticity in changing climates: a survey",
            authors=[{"name": "Alvarez, Maria"}],
            doi="10.1234/zebra27",
        )
        survivor = store.insert_ref(
            kind="paper",
            slug="zebraheld2",
            title="Zebra-Finch Neuroplasticity in Changing Climates — A Survey",
            authors=[{"name": "Alvarez, Maria"}],
        )

        with store.pool.connection() as conn:
            merged = _reconcile_orphan_stub(
                store,
                survivor_ref_id=survivor.id,
                file_stem="zebra27",
                conn=conn,
            )
            conn.commit()
        assert merged == stub.id

        with store.pool.connection() as conn:
            stub_row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' FROM refs WHERE ref_id=%s",
                (stub.id,),
            ).fetchone()
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.1234/zebra27'",
            ).fetchone()
        assert stub_row is not None and stub_row[0] is not None
        assert stub_row[1] == str(survivor.id)
        assert doi_owner is not None and doi_owner[0] == survivor.id

    def test_named_stub_twin_series_sibling_not_merged(self, store):
        """``pa<stub>.pdf`` naming a Part I stub while the bytes dedup
        against a Part II twin: the named-stub-wins fold must refuse too."""
        stub = self._doi_stub(
            store,
            "wanted26",
            self.PART_I,
            authors=[{"name": "Alvarez, Maria"}],
            doi="10.1234/series-i",
        )
        twin = store.insert_ref(
            kind="paper",
            slug="twin26",
            title=self.PART_II,
            authors=[{"name": "Becker, Tom"}],
        )
        with store.pool.connection() as conn:
            merged = _fold_into_named_stub(
                store,
                matched_ref_id=twin.id,
                file_stem=f"pa{stub.id}",
                pdf_path=Path(f"pa{stub.id}.pdf"),  # unreadable: passes
                conn=conn,
            )
            conn.commit()
        # Refused: the twin stays the result, the stub stays live.
        assert merged == twin.id
        with store.pool.connection() as conn:
            retired = conn.execute(
                "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) "
                "AND retired_at IS NOT NULL",
                ([stub.id, twin.id],),
            ).fetchall()
            event = conn.execute(
                "SELECT payload->>'reason' FROM ref_events "
                "WHERE ref_id=%s AND event='stub_reconcile_refused'",
                (twin.id,),
            ).fetchone()
        assert retired == []
        assert event is not None and event[0] == "series-marker-mismatch"

    def test_fetch_of_series_sibling_mints_new_ref_not_stub_upgrade(
        self, store, tmp_path: Path
    ):
        """End-to-end: a Part II PDF fetched *for* the Part I stub (named
        by its cite_key, sidecar pointing at it) must mint its own ref —
        never upgrade the stub's body nor inherit the stub's DOI."""
        stub = self._doi_stub(
            store,
            "special13",
            self.PART_I,
            authors=[{"name": "Alvarez, Maria"}, {"name": "Becker, Tom"}],
            doi="10.1234/series-i",
        )
        pdf = tmp_path / "special13.pdf"
        pdf.write_bytes(b"%PDF-1.4 part-ii")
        sha = hashlib.sha256(b"%PDF-1.4 part-ii").hexdigest()
        part_ii = dataclasses.replace(
            _fixture_paper(paper_id="partii1", doi=None, pdf_sha256=sha),
            title=self.PART_II,
            authors=[{"name": "Becker, Tom"}, {"name": "Alvarez, Maria"}],
        )
        with patch("precis.ingest.pipeline.extract_paper", return_value=part_ii):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id), store=store
            )

        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.ref_id != stub.id
        with store.pool.connection() as conn:
            stub_row = conn.execute(
                "SELECT retired_at, pdf_sha256 FROM refs WHERE ref_id=%s",
                (stub.id,),
            ).fetchone()
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.1234/series-i'",
            ).fetchone()
            n_body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (stub.id,),
            ).fetchone()[0]
        # Stub live, still bodiless, still owns its DOI.
        assert stub_row[0] is None and stub_row[1] is None
        assert doi_owner is not None and doi_owner[0] == stub.id
        assert n_body == 0


class TestSidecarFold:
    """A fetched PDF whose *extracted* identity doesn't dedup against any
    ref folds into the OA-fetch sidecar's designated stub in place —
    keeping the stub's good title/DOI — instead of minting a duplicate."""

    def test_folds_into_fold_ref_id_stub_in_place(self, store, tmp_path: Path):
        pdf = tmp_path / "download.pdf"
        pdf.write_bytes(b"%PDF-1.4 sidecar")
        sha = hashlib.sha256(b"%PDF-1.4 sidecar").hexdigest()

        # The stub the fetcher created: good title + DOI, no PDF yet.
        stub = store.insert_ref(
            kind="paper",
            slug="continuous83",
            title="Continuous deformations in random networks",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', '10.1016/0022-3093(83)90424-6', 'manual')",
                (stub.id,),
            )
            conn.commit()

        # Marker extracts metadata-poor content (no DOI) — nothing to dedup
        # against the stub, so without the sidecar this would mint a duplicate.
        poor = _fixture_paper(paper_id="anonpid7", doi=None, pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=poor):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id), store=store
            )

        assert isinstance(result, IngestResult)
        assert result.inserted is False  # folded, not a fresh insert
        assert result.ref_id == stub.id
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT pdf_sha256, title FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()
            nchunks = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s", (stub.id,)
            ).fetchone()[0]
            owners = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='pdf_sha256' AND id_value=%s",
                (sha,),
            ).fetchall()
        assert row[0] == sha  # promoted in place
        # Good stub metadata preserved — NOT overwritten by the poor extract.
        assert row[1] == "Continuous deformations in random networks"
        assert nchunks >= 1
        # Exactly one ref owns the new PDF — no duplicate minted.
        assert [o[0] for o in owners] == [stub.id]

    def test_invalid_fold_target_falls_through_to_insert(self, store, tmp_path: Path):
        # fold_ref_id points at a soft-deleted ref (e.g. a stub already
        # merged away) → not a valid fold target → normal insert, no crash.
        pdf = tmp_path / "d2.pdf"
        pdf.write_bytes(b"%PDF-1.4 d2")
        sha = hashlib.sha256(b"%PDF-1.4 d2").hexdigest()
        dead = store.insert_ref(kind="paper", slug="dead24", title="merged away")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET retired_at = now() WHERE ref_id = %s", (dead.id,)
            )
            conn.commit()
            assert _valid_fold_stub(dead.id, kind="paper", conn=conn) is None

        paper = _fixture_paper(paper_id="ftpid", doi="10.1/ft", pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=dead.id), store=store
            )
        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.ref_id != dead.id

    @pytest.mark.parametrize("suffix", ["", "-hedberg1987"])
    def test_handle_named_drop_folds_into_stub(self, store, tmp_path: Path, suffix):
        """gr479094: ``pa<id>.pdf`` / ``pa<id>-x.pdf`` with no sidecar and no
        id dedup folds into that wanted stub instead of minting a twin."""
        stub = store.insert_ref(kind="paper", slug="hedberg87", title="Wanted stub")
        pdf = tmp_path / f"pa{stub.id}{suffix}.pdf"
        pdf.write_bytes(b"%PDF-1.4 handle" + suffix.encode())
        sha = hashlib.sha256(b"%PDF-1.4 handle" + suffix.encode()).hexdigest()
        poor = _fixture_paper(
            paper_id="hpid" + str(len(suffix)), doi=None, pdf_sha256=sha
        )
        with patch("precis.ingest.pipeline.extract_paper", return_value=poor):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)
        assert result is not None
        assert result.inserted is False
        assert result.ref_id == stub.id
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT pdf_sha256, title FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()
        assert row[0] == sha
        assert row[1] == "Wanted stub"

    def _seed_twin(self, store, tmp_path: Path):
        """A live bodied paper holding the bytes ``b"%PDF-1.4 twin"``."""
        first = tmp_path / "twin.pdf"
        first.write_bytes(b"%PDF-1.4 twin")
        sha = hashlib.sha256(b"%PDF-1.4 twin").hexdigest()
        with patch(
            "precis.ingest.pipeline.extract_paper",
            return_value=_fixture_paper(
                paper_id="twinpid", doi="10.1/twin", pdf_sha256=sha
            ),
        ):
            twin = precis_add(PdfInput(pdf_path=first), store=store)
        assert twin is not None and twin.chunks_written == 2
        return twin, sha

    def test_named_stub_wins_over_sha_twin_fast_path(self, store, tmp_path: Path):
        """gr479362: ``pa<S>.pdf`` whose sha matches a live bodied twin must
        keep the named stub (the twin merges into it), not retire it."""
        twin, sha = self._seed_twin(store, tmp_path)
        stub = store.insert_ref(
            kind="paper", slug="wanted24", title="Quantum error correction wanted"
        )
        pdf = tmp_path / f"pa{stub.id}.pdf"
        pdf.write_bytes(b"%PDF-1.4 twin")

        with patch("precis.ingest.pipeline.extract_paper") as marker:
            result = precis_add(PdfInput(pdf_path=pdf), store=store)
        marker.assert_not_called()  # fast path, no Marker

        assert result is not None
        assert result.ref_id == stub.id
        with store.pool.connection() as conn:
            stub_row = conn.execute(
                "SELECT retired_at, pdf_sha256 FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()
            twin_row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' FROM refs WHERE ref_id=%s",
                (twin.ref_id,),
            ).fetchone()
            n_body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0", (stub.id,)
            ).fetchone()[0]
            n_twin_body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (twin.ref_id,),
            ).fetchone()[0]
            owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='pdf_sha256' AND id_value=%s",
                (sha,),
            ).fetchone()[0]
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.1/twin'"
            ).fetchone()[0]
        assert stub_row[0] is None  # the named handle stays live
        assert stub_row[1] == sha
        assert twin_row[0] is not None and twin_row[1] == str(stub.id)
        assert n_body == 1 and n_twin_body == 0  # body moved, not copied
        assert owner == stub.id and doi_owner == stub.id

    @staticmethod
    def _real_pdf(path: Path, text: str) -> str:
        import fitz

        doc = fitz.open()
        for _ in range(3):
            page = doc.new_page()
            page.insert_text((72, 72), text)
        doc.save(str(path))
        doc.close()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    CITING = (
        "A Computational Design Tool for Compliant Mechanisms. "
        "References: Howell and Midha 1994, A method for the design of "
        "compliant mechanisms (doi 10.9999/other)."
    )

    def _howell_stub(self, store):
        stub = store.insert_ref(
            kind="paper",
            slug="howell94",
            title="A loop-closure theory for pseudo-rigid-body models of mechanisms",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', '10.1115/1.2919359', 'manual')",
                (stub.id,),
            )
            conn.commit()
        return stub

    def test_handle_named_drop_of_citing_paper_does_not_fold(
        self, store, tmp_path: Path, caplog
    ):
        """Megaro 2017 only cites Howell-Midha: named pa<stub>.pdf must ingest
        as a fresh ref, warn naming the stub, and leave the stub untouched."""
        stub = self._howell_stub(store)
        pdf = tmp_path / f"pa{stub.id}.pdf"
        sha = self._real_pdf(pdf, self.CITING)
        paper = _fixture_paper(paper_id="megaro17", doi="10.1145/mega", pdf_sha256=sha)
        with caplog.at_level("WARNING", logger="precis.ingest.add"):
            with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
                result = precis_add(PdfInput(pdf_path=pdf), store=store)
        assert result is not None
        assert result.inserted is True
        assert result.ref_id != stub.id
        assert any(f"ref_id={stub.id}" in r.getMessage() for r in caplog.records)
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT retired_at, pdf_sha256 FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.1115/1.2919359'"
            ).fetchone()[0]
        assert row[0] is None and row[1] is None  # stub live, still bodiless
        assert doi_owner == stub.id

    def test_named_stub_wins_checks_identity_first(self, store, tmp_path: Path):
        """Sha-match twin path: a citing paper named pa<stub> must not hand
        its body to the stub (nor retire anything)."""
        stub = self._howell_stub(store)
        pdf = tmp_path / "megaro.pdf"
        sha = self._real_pdf(pdf, self.CITING)
        paper = _fixture_paper(paper_id="megaro18", doi="10.1145/mega2", pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            twin = precis_add(PdfInput(pdf_path=pdf), store=store)
        assert twin is not None
        named = tmp_path / f"pa{stub.id}.pdf"
        named.write_bytes(pdf.read_bytes())
        result = precis_add(PdfInput(pdf_path=named), store=store)
        assert result is not None and result.ref_id == twin.ref_id
        with store.pool.connection() as conn:
            retired = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id = ANY(%s)",
                ([stub.id, twin.ref_id],),
            ).fetchall()
        assert all(r[0] is None for r in retired)

    def test_named_stub_uncorroborated_leaves_both_live(
        self, store, tmp_path: Path, caplog
    ):
        """Title shares nothing with the twin: refuse (warning names the twin),
        never retire the named stub, dedup result is the twin as before."""
        twin, _ = self._seed_twin(store, tmp_path)
        stub = store.insert_ref(
            kind="paper", slug="other24", title="Metal graphene nanotube networks"
        )
        pdf = tmp_path / f"pa{stub.id}.pdf"
        pdf.write_bytes(b"%PDF-1.4 twin")
        with caplog.at_level("WARNING", logger="precis.ingest.add"):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)
        assert result is not None and result.ref_id == twin.ref_id
        assert any(
            f"twin ref_id={twin.ref_id}" in r.getMessage() for r in caplog.records
        )
        with store.pool.connection() as conn:
            retired = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id = ANY(%s)",
                ([stub.id, twin.ref_id],),
            ).fetchall()
        assert all(r[0] is None for r in retired)

    def test_handle_named_drop_on_bodied_ref_falls_back(self, store, tmp_path: Path):
        """Handle naming a paper that already has a body is not a stub:
        normal insert, the existing paper is untouched."""
        sha0 = hashlib.sha256(b"%PDF-1.4 first").hexdigest()
        first = tmp_path / "first.pdf"
        first.write_bytes(b"%PDF-1.4 first")
        with patch(
            "precis.ingest.pipeline.extract_paper",
            return_value=_fixture_paper(
                paper_id="bodied1", doi="10.1/b1", pdf_sha256=sha0
            ),
        ):
            owner = precis_add(PdfInput(pdf_path=first), store=store)
        assert owner is not None
        pdf = tmp_path / f"pa{owner.ref_id}.pdf"
        pdf.write_bytes(b"%PDF-1.4 second")
        sha = hashlib.sha256(b"%PDF-1.4 second").hexdigest()
        other = _fixture_paper(paper_id="bodied2", doi="10.1/b2", pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=other):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)
        assert result is not None
        assert result.inserted is True
        assert result.ref_id != owner.ref_id
        with store.pool.connection() as conn:
            assert (
                conn.execute(
                    "SELECT pdf_sha256 FROM refs WHERE ref_id=%s", (owner.ref_id,)
                ).fetchone()[0]
                == sha0
            )

    def test_handle_named_drop_wrong_kind_not_folded(self, store, tmp_path: Path):
        draft = store.insert_ref(kind="draft", slug="mydraft", title="a draft")
        pdf = tmp_path / f"pa{draft.id}.pdf"
        pdf.write_bytes(b"%PDF-1.4 wk")
        sha = hashlib.sha256(b"%PDF-1.4 wk").hexdigest()
        paper = _fixture_paper(paper_id="wkpid", doi="10.1/wk", pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)
        assert result is not None
        assert result.inserted is True
        assert result.ref_id != draft.id
        with store.pool.connection() as conn:
            assert (
                conn.execute(
                    "SELECT retired_at FROM refs WHERE ref_id=%s", (draft.id,)
                ).fetchone()[0]
                is None
            )

    def test_handle_stem_parse(self):
        from precis.ingest.add import _handle_stem_ref_id

        assert _handle_stem_ref_id("pa343399") == 343399
        assert _handle_stem_ref_id("PA12-x y") == 12
        assert _handle_stem_ref_id("pa") is None
        assert _handle_stem_ref_id("pa12x") is None
        assert _handle_stem_ref_id("xpa12") is None
        # da<N> names a datasheet stub the same way (gr520099).
        assert _handle_stem_ref_id("da343399") == 343399
        assert _handle_stem_ref_id("DA12-rev b") == 12
        assert _handle_stem_ref_id("da") is None
        assert _handle_stem_ref_id("da12x") is None

    def test_da_stem_drop_fills_datasheet_stub(self, store, tmp_path: Path):
        """gr520099: ``da<N>.pdf`` in ``inbox/datasheets/`` folds into the
        named bodiless datasheet stub — the manual-fill counterpart of a
        ``pa<N>.pdf`` paper-stub fill."""
        stub = store.insert_ref(
            kind="datasheet",
            slug="kxob25",
            title="KOA KXOB25-05X3F",
            meta={"part_lcsc": "C5358484"},
        )
        pdf = tmp_path / f"da{stub.id}.pdf"
        pdf.write_bytes(b"%PDF-1.4 ds")
        sha = hashlib.sha256(b"%PDF-1.4 ds").hexdigest()
        paper = _fixture_paper(paper_id="dsfill1", doi=None, pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(
                PdfInput(pdf_path=pdf, as_kind="datasheet"), store=store
            )
        assert result is not None
        assert result.ref_id == stub.id
        assert result.inserted is False
        ref = store.get_ref(kind="datasheet", id=stub.id)
        assert ref is not None and ref.pdf_sha256 == sha
        # …and it leaves the manual-fill backlog once filled.
        assert store.stub_backlog(kind="datasheet") == []

    def test_new_ref_branch_folds_orphan_stub_by_filename(self, store, tmp_path: Path):
        """Root-cause fix: the *first* ingest of a paper (a dedup miss →
        new ref) must still fold the orphan stub it was fetched for, even
        with no sidecar. Previously this reconcile ran only on the
        dedup-*hit* branches, so a metadata-mismatched paper stayed split
        until a second ingest."""
        pdf = tmp_path / "fair26.pdf"
        pdf.write_bytes(b"%PDF-1.4 fair")
        sha = hashlib.sha256(b"%PDF-1.4 fair").hexdigest()

        # Orphan stub: good full DOI, named after its cite_key (= file stem).
        stub = store.insert_ref(
            kind="paper", slug="fair26", title="Quantum Error Correction in Practice"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', '10.17352/gjmccr.000235', 'manual')",
                (stub.id,),
            )
            conn.commit()

        # Extracted DOI is truncated → misses the stub → new-ref branch.
        paper = _fixture_paper(
            paper_id="chetrypid",
            cite_key_prefix="chetry26",
            doi="10.17352/gjmccr",
            pdf_sha256=sha,
        )
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(PdfInput(pdf_path=pdf), store=store)  # no sidecar

        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.ref_id != stub.id
        with store.pool.connection() as conn:
            stub_row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' FROM refs WHERE ref_id=%s",
                (stub.id,),
            ).fetchone()
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.17352/gjmccr.000235'"
            ).fetchone()
        assert stub_row[0] is not None  # stub soft-deleted
        assert stub_row[1] == str(result.ref_id)  # provenance → survivor
        assert doi_owner is not None and doi_owner[0] == result.ref_id  # DOI migrated


class TestFoldConflictArbitration:
    """gr513878: a related-article DOI in the fetched file must not keep
    the PDF from folding into the stub it was fetched FOR.

    The incident: ``a26aqd.pdf`` (named for the stub's cite_key, sidecar
    pointing at it) typeset the "Related research article" 2019
    J. Microbiol. Methods DOI ahead of the article's own mex DOI.
    Extraction trusted the foreign DOI, the conflict gate refused the
    fold, and ingest minted a duplicate ref holding the wrong paper's
    metadata. Arbitration now re-checks the rendered text / filename
    stem before letting the refusal mint a twin.
    """

    MEX_TITLE = (
        "A lyophilization-compatible colorimetric LAMP assay for cold "
        "chain-free, extraction-free and rapid post-enrichment detection "
        "of E. coli"
    )
    RELATED_TITLE = (
        "Xylenol orange-based loop-mediated DNA isothermal amplification "
        "for sensitive naked-eye detection of Escherichia coli"
    )
    # The MethodsX first-page shape: the related article's DOI precedes
    # the article's own in extraction order.
    RELATED_FIRST = (
        "Methods X 13 (2026) 104138\n"
        "journal homepage: www.elsevier.com/locate/mex\n"
        "A lyophilization-compatible colorimetric LAMP assay for cold\n"
        "chain-free, extraction-free and rapid post-enrichment detection "
        "of E. coli\n"
        "Wansadaj Jaroenram, Yada Ongchanchai, Prachumporn Nounurai\n"
        "Related research article W. Jaroenram, P. Cecere, P.P. Pompa, "
        "Xylenol\n"
        "orange-based loop-mediated DNA isothermal amplification for "
        "sensitive\n"
        "naked-eye detection of Escherichia coli, J. Microbiol. Methods "
        "156 (2019).\n"
        "https://doi.org/10.1016/j.mimet.2018.11.020\n"
        "https://doi.org/10.1016/j.mex.2026.104138\n"
    )
    # A citing paper: shares the related-article DOI but none of the
    # stub's title words nor its DOI — the misserved-file case.
    CITING = (
        "A Computational Design Tool for Compliant Mechanisms.\n"
        "References: Jaroenram et al., Xylenol orange-based LAMP "
        "(doi https://doi.org/10.1016/j.mimet.2018.11.020).\n"
    )

    @staticmethod
    def _real_pdf(path: Path, text: str) -> str:
        import fitz

        doc = fitz.open()
        for _ in range(3):
            page = doc.new_page()
            page.insert_text((72, 72), text)
        doc.save(str(path))
        doc.close()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _mex_stub(self, store):
        """The fetched-for stub: cite_key a26aqd, mex DOI, no PDF yet."""
        stub = store.insert_ref(
            kind="paper",
            slug="a26aqd",
            title=self.MEX_TITLE,
            authors=[{"name": "Jaroenram, Wansadaj"}],
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', '10.1016/j.mex.2026.104138', 'manual')",
                (stub.id,),
            )
            conn.commit()
        return stub

    def _foreign_paper(self, sha: str) -> Any:
        """What the incident's extraction returned: the related article's
        DOI and metadata (enrichment followed the foreign DOI)."""
        return dataclasses.replace(
            _fixture_paper(
                paper_id="a26aqdpid",
                doi="10.1016/j.mimet.2018.11.020",
                pdf_sha256=sha,
            ),
            title=self.RELATED_TITLE,
            authors=[{"name": "Jaroenram, W."}],
        )

    def test_related_doi_conflict_folds_into_stub(self, store, tmp_path: Path):
        stub = self._mex_stub(store)
        pdf = tmp_path / "a26aqd.pdf"
        sha = self._real_pdf(pdf, self.RELATED_FIRST)
        with patch(
            "precis.ingest.pipeline.extract_paper",
            return_value=self._foreign_paper(sha),
        ):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id), store=store
            )

        assert isinstance(result, IngestResult)
        assert result.inserted is False  # folded, not a fresh mint
        assert result.ref_id == stub.id
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT pdf_sha256, title FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()
            n_refs = conn.execute("SELECT count(*) FROM refs").fetchone()[0]
            n_body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (stub.id,),
            ).fetchone()[0]
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.1016/j.mex.2026.104138'",
            ).fetchone()
            event = conn.execute(
                "SELECT payload FROM ref_events WHERE ref_id=%s "
                "AND event='attach_doi_overridden'",
                (stub.id,),
            ).fetchone()
        assert row[0] == sha
        assert row[1] == self.MEX_TITLE  # stub metadata kept
        assert n_refs == 1  # no duplicate minted
        assert n_body >= 1
        assert doi_owner is not None and doi_owner[0] == stub.id
        assert event is not None
        payload = dict(event[0])
        assert payload["extracted_doi"] == "10.1016/j.mimet.2018.11.020"
        assert payload["target_doi"] == "10.1016/j.mex.2026.104138"

    def test_citing_paper_still_refused(self, store, tmp_path: Path):
        """Stem + sidecar alone don't fold a file whose title actively
        disagrees — a misserved/citing PDF mints its own ref."""
        stub = self._mex_stub(store)
        pdf = tmp_path / "a26aqd.pdf"
        sha = self._real_pdf(pdf, self.CITING)
        paper = dataclasses.replace(
            self._foreign_paper(sha),
            title="A Computational Design Tool for Compliant Mechanisms",
            authors=[{"name": "Megaro, Kenneth"}],
        )
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id), store=store
            )

        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.ref_id != stub.id
        with store.pool.connection() as conn:
            stub_row = conn.execute(
                "SELECT retired_at, pdf_sha256 FROM refs WHERE ref_id=%s",
                (stub.id,),
            ).fetchone()
            n_body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (stub.id,),
            ).fetchone()[0]
            event = conn.execute(
                "SELECT 1 FROM ref_events WHERE ref_id=%s "
                "AND event='attach_doi_overridden'",
                (stub.id,),
            ).fetchone()
            doi_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='doi' AND id_value='10.1016/j.mex.2026.104138'",
            ).fetchone()
        # Stub live, still bodiless, still owns its DOI — and no override
        # was journalled.
        assert stub_row[0] is None and stub_row[1] is None
        assert n_body == 0
        assert event is None
        assert doi_owner is not None and doi_owner[0] == stub.id

    def test_unreadable_pdf_folds_on_cite_key_stem(self, store, tmp_path: Path):
        """No text to check: the fetcher's cite_key filename alone carries
        the fold — extraction may still have produced the foreign DOI."""
        stub = self._mex_stub(store)
        pdf = tmp_path / "a26aqd.pdf"
        pdf.write_bytes(b"%PDF-1.4 unreadable")
        sha = hashlib.sha256(b"%PDF-1.4 unreadable").hexdigest()
        with patch(
            "precis.ingest.pipeline.extract_paper",
            return_value=self._foreign_paper(sha),
        ):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id), store=store
            )

        assert isinstance(result, IngestResult)
        assert result.inserted is False
        assert result.ref_id == stub.id
        with store.pool.connection() as conn:
            event = conn.execute(
                "SELECT payload->>'reason' FROM ref_events WHERE ref_id=%s "
                "AND event='attach_doi_overridden'",
                (stub.id,),
            ).fetchone()
        assert event is not None
        assert event[0] == "fold_conflict_arbitration"


class TestSidecarFoldBodilessWithSha:
    """gr465474: a bodiless ref that already holds a stored PDF sha is a
    valid fold target — a re-fetch of a *different* file must land on it,
    not mint a new anonymous ref."""

    OLD_SHA = hashlib.sha256(b"%PDF-1.4 stored-old").hexdigest()

    def _seed(
        self,
        store,
        slug: str,
        *,
        kind: str = "paper",
        body: bool = False,
        with_sha: bool = True,
    ):
        ref = store.insert_ref(kind=kind, slug=slug, title="Stored bodiless")
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', '10.1000/bodiless-seed', 'manual')",
                (ref.id,),
            )
            if with_sha:
                conn.execute(
                    "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
                    "size_bytes, storage_path) "
                    "VALUES (%s, %s, 1, 10, '/tmp/old.pdf')",
                    (self.OLD_SHA, self.OLD_SHA),
                )
                conn.execute(
                    "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s",
                    (self.OLD_SHA, ref.id),
                )
                conn.execute(
                    "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                    "VALUES (%s, 'pdf_sha256', %s, 'manual')",
                    (ref.id, self.OLD_SHA),
                )
            if body:
                conn.execute(
                    "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
                    "VALUES (%s, 0, 'paragraph', 'existing body', '{}'::jsonb)",
                    (ref.id,),
                )
            conn.commit()
        return ref

    @staticmethod
    def _counts(store, ref_id: int) -> tuple[int, int]:
        with store.pool.connection() as conn:
            refs = conn.execute("SELECT count(*) FROM refs").fetchone()[0]
            body = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND ord >= 0",
                (ref_id,),
            ).fetchone()[0]
        return int(refs), int(body)

    def _ingest_pdf(self, store, tmp_path: Path, ref_id: int, doi: str | None = None):
        pdf = tmp_path / "new.pdf"
        pdf.write_bytes(b"%PDF-1.4 fetched-new")
        sha = hashlib.sha256(b"%PDF-1.4 fetched-new").hexdigest()
        anon = _fixture_paper(paper_id="anonbl01", doi=doi, pdf_sha256=sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=anon):
            result = precis_add(PdfInput(pdf_path=pdf, fold_ref_id=ref_id), store=store)
        return result, sha

    def test_bodiless_sha_target_gets_body_no_new_ref(self, store, tmp_path: Path):
        ref = self._seed(store, "bodiless1")
        refs_before, _ = self._counts(store, ref.id)
        result, sha = self._ingest_pdf(store, tmp_path, ref.id)

        assert isinstance(result, IngestResult)
        assert result.ref_id == ref.id
        refs_after, body = self._counts(store, ref.id)
        assert refs_after == refs_before
        assert body >= 1
        with store.pool.connection() as conn:
            owners = {
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT ref_id FROM ref_identifiers "
                    "WHERE id_kind='pdf_sha256' AND id_value = ANY(%s)",
                    ([self.OLD_SHA, sha],),
                ).fetchall()
            }
            registered = {
                r[0]
                for r in conn.execute(
                    "SELECT id_value FROM ref_identifiers WHERE ref_id=%s "
                    "AND id_kind='pdf_sha256'",
                    (ref.id,),
                ).fetchall()
            }
        assert owners == {ref.id}
        assert registered == {self.OLD_SHA, sha}

    def test_conflicting_journal_doi_refuses_fold(self, store, tmp_path: Path):
        # The fetched file names a different journal DOI than the target:
        # wrong paper, so no chunks land on the target.
        ref = self._seed(store, "bodiless3")
        result, _ = self._ingest_pdf(store, tmp_path, ref.id, doi="10.1000/other-paper")
        assert isinstance(result, IngestResult)
        assert result.ref_id != ref.id
        assert self._counts(store, ref.id)[1] == 0

    @pytest.mark.parametrize(
        "doi", ["10.48550/arXiv.2410.14854", "10.1000/BODILESS-SEED"]
    )
    def test_preprint_or_same_doi_still_folds(self, store, tmp_path: Path, doi: str):
        # A preprint DOI is a legitimate alternate copy; a case-variant of
        # the target's own DOI is the same paper.
        ref = self._seed(store, f"bodiless4{doi[-1].lower()}")
        result, _ = self._ingest_pdf(store, tmp_path, ref.id, doi=doi)
        assert isinstance(result, IngestResult)
        assert result.ref_id == ref.id
        assert self._counts(store, ref.id)[1] >= 1

    def test_concurrent_upgrades_of_one_ref_serialise(self, store):
        # Two different files for one bodiless ref: the second upgrade waits
        # on the row lock until the first commits, then sees the body and
        # writes no chunks (no interleaving under ON CONFLICT DO NOTHING).
        import threading

        from precis.ingest.db_writer import register_aliases_and_maybe_upgrade

        ref = self._seed(store, "bodiless5")
        sha_a = hashlib.sha256(b"file-a").hexdigest()
        sha_b = hashlib.sha256(b"file-b").hexdigest()
        paper_a = _fixture_paper(paper_id="anonlka1", doi=None, pdf_sha256=sha_a)
        paper_b = _fixture_paper(paper_id="anonlkb1", doi=None, pdf_sha256=sha_b)
        written_b: list[int] = []
        b_started = threading.Event()

        def second() -> None:
            with store.pool.connection() as conn_b:
                b_started.set()
                written_b.append(
                    register_aliases_and_maybe_upgrade(ref.id, paper_b, conn=conn_b)
                )
                conn_b.commit()

        with store.pool.connection() as conn_a:
            written_a = register_aliases_and_maybe_upgrade(ref.id, paper_a, conn=conn_a)
            worker = threading.Thread(target=second)
            worker.start()
            assert b_started.wait(10)
            worker.join(1.0)
            assert worker.is_alive(), "second upgrade did not wait for the row lock"
            conn_a.commit()
        worker.join(10)
        assert not worker.is_alive()
        assert written_a >= 1
        assert written_b == [0]
        body_a = sum(1 for c in paper_a.chunks if c.ord >= 0)
        assert self._counts(store, ref.id)[1] == body_a

    def test_target_with_body_is_attach_only(self, store, tmp_path: Path):
        # A shaless ref that already has a body (markup-ingested): still a
        # valid fold target; register_aliases_and_maybe_upgrade attaches the
        # PDF but writes no chunks.
        ref = self._seed(store, "bodied1", body=True, with_sha=False)
        refs_before, body_before = self._counts(store, ref.id)
        result, sha = self._ingest_pdf(store, tmp_path, ref.id)

        assert isinstance(result, IngestResult)
        assert result.ref_id == ref.id
        refs_after, body_after = self._counts(store, ref.id)
        assert refs_after == refs_before
        assert body_after == body_before == 1
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT pdf_sha256 FROM refs WHERE ref_id=%s", (ref.id,)
            ).fetchone()
        assert row[0] == sha

    def test_sha_and_body_target_is_not_a_fold_target(self, store, tmp_path: Path):
        ref = self._seed(store, "bodied2", body=True)
        with store.pool.connection() as conn:
            assert _valid_fold_stub(ref.id, kind="paper", conn=conn) is None
        _, body_before = self._counts(store, ref.id)
        result, _ = self._ingest_pdf(store, tmp_path, ref.id)
        assert isinstance(result, IngestResult)
        assert result.ref_id != ref.id
        assert self._counts(store, ref.id)[1] == body_before == 1

    def test_retired_and_wrong_kind_targets_fall_through(self, store, tmp_path: Path):
        retired = self._seed(store, "bodiless2")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET retired_at = now() WHERE ref_id=%s", (retired.id,)
            )
            conn.commit()
            assert _valid_fold_stub(retired.id, kind="paper", conn=conn) is None
            assert _valid_fold_stub(retired.id, kind="draft", conn=conn) is None
        result, _ = self._ingest_pdf(store, tmp_path, retired.id)
        assert isinstance(result, IngestResult)
        assert result.inserted is True
        assert result.ref_id != retired.id

        with store.pool.connection() as conn:
            wrong = store.insert_ref(kind="draft", slug="wrongkind1", title="d")
            assert _valid_fold_stub(wrong.id, kind="paper", conn=conn) is None

    def test_markup_variant_folds_into_bodiless_sha_target(self, store, tmp_path: Path):
        ref = self._seed(store, "bodiless3")
        refs_before, _ = self._counts(store, ref.id)
        markup = tmp_path / "bodiless3.xml"
        markup.write_bytes(b"<xml>real enough</xml>")
        paper = _fixture_paper(paper_id="anonbl03", doi=None)
        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup", return_value=paper
        ):
            result = precis_add(
                MarkupInput(markup_path=markup, fmt="jats", fold_ref_id=ref.id),
                store=store,
            )
        assert result is not None
        assert result.ref_id == ref.id
        refs_after, body = self._counts(store, ref.id)
        assert refs_after == refs_before
        assert body >= 1


class TestMarkupParseFailureRecovery:
    """gr161905: on a MarkupParseError, the companion PDF (tagged
    ``printable_only`` at fetch time so it never independently races
    Marker against this markup) is the deterministic OCR fallback,
    recovered right here in this same process — not via a cross-host
    race on which trigger a watcher reaches first."""

    def test_clears_printable_only_when_companion_still_in_inbox(
        self, store, tmp_path: Path
    ) -> None:
        stub = store.insert_ref(kind="paper", slug="park83", title="Parked stub")
        markup = tmp_path / "park83.xml"
        markup.write_bytes(b"<xml>not real jats</xml>")
        pdf = tmp_path / "park83.pdf"
        pdf.write_bytes(b"%PDF-1.4 park")

        write_sidecar(
            markup,
            ref_id=stub.id,
            identifiers={"doi": "10.1000/markup-leg-doi"},
            source="fetcher:europepmc_jats",
            source_format="jats",
            companion_pdf="park83.pdf",
        )
        write_sidecar(
            pdf,
            ref_id=stub.id,
            identifiers={"doi": "10.1000/pdf-leg-doi", "arxiv": "2401.99999"},
            source="fetcher:arxiv",
            printable_only=True,
        )

        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup",
            side_effect=MarkupParseError("no <body>", fmt="jats"),
        ):
            # Terminal parse failure now signals the spent trigger to the
            # watcher via MarkupTriggerSpent (distinct from the claim-
            # contention ``None``) — after the recovery below has run.
            with pytest.raises(MarkupTriggerSpent):
                precis_add(
                    MarkupInput(markup_path=markup, fmt="jats", fold_ref_id=stub.id),
                    store=store,
                )

        pdf_sc = read_sidecar(pdf)
        assert pdf_sc is not None
        assert pdf_sc.printable_only is False
        # gr161905 recovery must clear printable_only WITHOUT clobbering the
        # companion's own provenance with the markup trigger's — a re-fetched
        # Elsevier companion whose source got overwritten to
        # fetcher:europepmc_jats would silently bypass the gr162364
        # Elsevier-truncation guard (which gates on sidecar.source).
        assert pdf_sc.source == "fetcher:arxiv"
        assert pdf_sc.identifiers == {
            "doi": "10.1000/pdf-leg-doi",
            "arxiv": "2401.99999",
        }

    def test_ocrs_stored_copy_when_companion_already_attached(
        self, store, tmp_path: Path
    ) -> None:
        # The companion PDF already landed as an attach-only printable
        # (has_body False, pdf_sha256 set) — simulate that state directly,
        # then confirm a markup parse failure triggers the synchronous OCR
        # fallback on the stored copy.
        pdf_bytes = b"%PDF-1.4 already-attached-printable"
        sha = hashlib.sha256(pdf_bytes).hexdigest()
        stored_dir = tmp_path / "corpus"
        stored_dir.mkdir()
        stored = stored_dir / "stored.pdf"
        stored.write_bytes(pdf_bytes)

        stub = store.insert_ref(kind="paper", slug="attached83", title="Attached")
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
                "size_bytes, storage_path) VALUES (%s, %s, %s, %s, %s)",
                (sha, sha, 1, len(pdf_bytes), str(stored)),
            )
            conn.execute(
                "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s",
                (sha, stub.id),
            )
            conn.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
                "VALUES ('pdf_sha256', %s, %s, 'fetcher:arxiv')",
                (sha, stub.id),
            )
            conn.commit()

        markup = tmp_path / "attached83.xml"
        markup.write_bytes(b"<xml>not real jats</xml>")
        write_sidecar(
            markup,
            ref_id=stub.id,
            identifiers={},
            source="fetcher:europepmc_jats",
            source_format="jats",
            companion_pdf="already-moved.pdf",  # no longer sitting in the inbox
        )

        full_paper = _fixture_paper(paper_id="attachpid", doi=None, pdf_sha256=sha)
        with (
            patch(
                "precis.ingest.pipeline.extract_paper_from_markup",
                side_effect=MarkupParseError("no <body>", fmt="jats"),
            ),
            patch(
                "precis.ingest.pipeline.extract_paper",
                return_value=full_paper,
            ),
        ):
            # The markup trigger is spent (raises), but the synchronous OCR
            # fallback on the stored companion copy still runs first.
            with pytest.raises(MarkupTriggerSpent):
                precis_add(
                    MarkupInput(markup_path=markup, fmt="jats", fold_ref_id=stub.id),
                    store=store,
                )

        with store.pool.connection() as conn:
            nchunks = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s", (stub.id,)
            ).fetchone()[0]
        assert nchunks == 2  # the OCR fallback populated the body (+ card)

    def test_no_recovery_without_fold_ref_id(self, tmp_path: Path, store) -> None:
        # A manually-dropped markup file (no sidecar, no fold target) — there's
        # nothing to OCR-recover, but the trigger is still terminally
        # unparseable, so it signals MarkupTriggerSpent (the watcher routes a
        # sidecar-less spent trigger to errors/). The recovery attempt itself
        # must no-op cleanly, not raise some *other* error.
        markup = tmp_path / "manual.xml"
        markup.write_bytes(b"<xml>not real jats</xml>")
        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup",
            side_effect=MarkupParseError("no <body>", fmt="jats"),
        ):
            with pytest.raises(MarkupTriggerSpent):
                precis_add(MarkupInput(markup_path=markup, fmt="jats"), store=store)


class TestMarkupOutcomeJournal:
    """gripe 372781: how a markup trigger resolved must land on the paper's
    OWN event log, not only in the worker log.

    Before this, ``get(kind='paper', view='log')`` showed an
    ``elsevier_xml fetch_ok`` and then nothing — a paper left holding an
    entitlement-preview PDF body because its XML never parsed was
    indistinguishable from a genuine full-text markup ingest without
    reading the chunks by hand.
    """

    @staticmethod
    def _events(store, ref_id: int) -> list[tuple[str, str, dict]]:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT source, event, payload FROM ref_events "
                "WHERE ref_id = %s AND source LIKE 'markup:%%' ORDER BY event_id",
                (ref_id,),
            ).fetchall()
        return [(str(r[0]), str(r[1]), dict(r[2] or {})) for r in rows]

    def test_parse_failure_is_journalled_on_the_fold_ref(
        self, store, tmp_path: Path
    ) -> None:
        stub = store.insert_ref(kind="paper", slug="jrnlfail83", title="Parked")
        markup = tmp_path / "jrnlfail83.xml"
        markup.write_bytes(b"<xml>not real elsevier</xml>")

        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup",
            side_effect=MarkupParseError("Elsevier XML: no <body>", fmt="elsevier_xml"),
        ):
            with pytest.raises(MarkupTriggerSpent):
                precis_add(
                    MarkupInput(
                        markup_path=markup,
                        fmt="elsevier_xml",
                        fold_ref_id=stub.id,
                    ),
                    store=store,
                )

        events = self._events(store, stub.id)
        assert [(src, ev) for src, ev, _ in events] == [
            ("markup:elsevier_xml", "markup_parse_failed")
        ]
        payload = events[0][2]
        assert payload["fmt"] == "elsevier_xml"
        assert payload["file"] == "jrnlfail83.xml"
        # The reason has to survive into the payload — "no <body>" is
        # precisely the entitlement signal an operator is looking for.
        assert "no <body>" in payload["error"]

    def test_new_ref_ingest_is_journalled_with_its_chunk_count(
        self, store, tmp_path: Path
    ) -> None:
        markup = tmp_path / "jrnlnew83.xml"
        markup.write_bytes(b"<xml>real enough</xml>")
        paper = _fixture_paper(paper_id="jrnlnewpid", doi="10.1000/jrnl-new")

        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup",
            return_value=paper,
        ):
            result = precis_add(
                MarkupInput(markup_path=markup, fmt="elsevier_xml"), store=store
            )

        assert result is not None
        events = self._events(store, result.ref_id)
        assert [(src, ev) for src, ev, _ in events] == [
            ("markup:elsevier_xml", "markup_ingested")
        ]
        payload = events[0][2]
        assert payload["ref_state"] == "new"
        # The chunk count is the whole point: a "successful" markup ingest
        # that produced a handful of chunks is the thin-paper signal.
        assert payload["chunks_written"] == result.chunks_written

    def test_attach_only_fold_is_journalled_as_zero_chunks(
        self, store, tmp_path: Path
    ) -> None:
        # A ref that already has a body: the markup folds in attach-only and
        # writes NO chunks (db_writer.register_aliases_and_maybe_upgrade).
        # That outcome looks identical to a body-populating ingest from the
        # outside, which is exactly why it needs journalling.
        first = tmp_path / "jrnlfold83.xml"
        first.write_bytes(b"<xml>first</xml>")
        paper = _fixture_paper(paper_id="jrnlfoldpid", doi="10.1000/jrnl-fold")
        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup",
            return_value=paper,
        ):
            first_result = precis_add(
                MarkupInput(markup_path=first, fmt="elsevier_xml"), store=store
            )
        assert first_result is not None

        second = tmp_path / "jrnlfold83-again.xml"
        second.write_bytes(b"<xml>second</xml>")
        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup",
            return_value=paper,
        ):
            second_result = precis_add(
                MarkupInput(markup_path=second, fmt="elsevier_xml"), store=store
            )

        assert second_result is not None
        assert second_result.ref_id == first_result.ref_id
        events = self._events(store, first_result.ref_id)
        assert [ev for _, ev, _ in events] == ["markup_ingested", "markup_ingested"]
        assert events[1][2]["ref_state"] == "folded"
        assert events[1][2]["chunks_written"] == 0

    def test_manual_drop_without_fold_ref_journals_nothing(
        self, store, tmp_path: Path
    ) -> None:
        # No sidecar stub to attach an event to. Must no-op cleanly rather
        # than raise some other error on the way out.
        markup = tmp_path / "jrnlmanual.xml"
        markup.write_bytes(b"<xml>not real</xml>")
        with patch(
            "precis.ingest.pipeline.extract_paper_from_markup",
            side_effect=MarkupParseError("no <body>", fmt="elsevier_xml"),
        ):
            with pytest.raises(MarkupTriggerSpent):
                precis_add(
                    MarkupInput(markup_path=markup, fmt="elsevier_xml"), store=store
                )

        with store.pool.connection() as conn:
            n = conn.execute(
                "SELECT count(*) FROM ref_events WHERE source LIKE 'markup:%'"
            ).fetchone()[0]
        assert n == 0


class TestPdfNoBodyJournal:
    """gr453860: the PDF leg journals a ``no_body`` event, with a reason,
    whenever it leaves a ref without an ``ord >= 0`` chunk."""

    def _ingest(self, store, tmp_path: Path, *, printable_only: bool, with_body: bool):
        raw = b"%PDF-1.4 nobody" + (b"1" if with_body else b"0")
        pdf = tmp_path / "nobody.pdf"
        pdf.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        stub = store.insert_ref(kind="paper", slug="nobody24", title="Stub")
        paper = _fixture_paper(paper_id="anonnb01", doi=None, pdf_sha256=sha)
        if not with_body:
            paper = dataclasses.replace(
                paper, chunks=[c for c in paper.chunks if c.ord < 0]
            )
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            precis_add(
                PdfInput(
                    pdf_path=pdf, fold_ref_id=stub.id, printable_only=printable_only
                ),
                store=store,
            )
        with store.pool.connection() as conn:
            return conn.execute(
                "SELECT payload->>'reason' FROM ref_events "
                "WHERE ref_id=%s AND source='ingest:pdf' AND event='no_body'",
                (stub.id,),
            ).fetchall()

    def test_empty_extraction_journals_reason(self, store, tmp_path: Path):
        rows = self._ingest(store, tmp_path, printable_only=False, with_body=False)
        assert [r[0] for r in rows] == ["extraction_empty"]

    def test_printable_only_journals_deferred(self, store, tmp_path: Path):
        rows = self._ingest(store, tmp_path, printable_only=True, with_body=False)
        assert [r[0] for r in rows] == ["deferred_printable_only"]

    def test_body_present_journals_nothing(self, store, tmp_path: Path):
        rows = self._ingest(store, tmp_path, printable_only=False, with_body=True)
        assert rows == []


class TestPrintableOnlyFold:
    """gr506757: a ``printable_only`` companion whose embedded DocInfo names
    a *different* paper (Elsevier stamps some companions with a predecessor
    paper's DOI/title) must attach to its sidecar ref on rendered-text
    identity — and a refused fold must never mint a phantom ref."""

    TARGET_DOI = "10.1016/j.mex.2026.104138"
    BOGUS_DOI = "10.1016/j.mimet.2018.11.020"
    TARGET_TITLE = (
        "A lyophilization-compatible colorimetric LAMP assay for "
        "cold chain-free detection"
    )

    @staticmethod
    def _real_pdf(path: Path, text: str) -> str:
        import fitz

        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), text)
        doc.save(str(path))
        doc.close()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _bodied_stub(self, store, *, slug: str, doi: str):
        stub = store.insert_ref(kind="paper", slug=slug, title=self.TARGET_TITLE)
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', %s, 'manual')",
                (stub.id, doi),
            )
            conn.execute(
                "INSERT INTO chunks (ref_id, set_by, ord, chunk_kind, text, meta) "
                "VALUES (%s, 'system', 0, 'paragraph', 'markup body', '{}')",
                (stub.id,),
            )
            conn.commit()
        return stub

    def _companion_paper(self, sha: str) -> PaperToWrite:
        """What ``extract_paper(printable_only=True)`` yields from a
        DocInfo-lying companion: a bogus DOI and zero chunks."""
        return dataclasses.replace(
            _fixture_paper(paper_id="boguspid", doi=self.BOGUS_DOI, pdf_sha256=sha),
            chunks=[],
            content_hash=None,
            pdf_role="main",
        )

    def _n_paper_refs(self, store) -> int:
        with store.pool.connection() as conn:
            return int(
                conn.execute("SELECT count(*) FROM refs WHERE kind='paper'").fetchone()[
                    0
                ]
            )

    def _ingest_events(self, store, ref_id: int):
        with store.pool.connection() as conn:
            return conn.execute(
                "SELECT event, payload FROM ref_events "
                "WHERE ref_id=%s AND source='ingest:pdf' ORDER BY event_id",
                (ref_id,),
            ).fetchall()

    def test_doi_conflict_attaches_on_rendered_identity(self, store, tmp_path: Path):
        """Incident shape: embedded DOI conflicts with the fold target, but
        the rendered pages carry the target's DOI — attach, don't mint."""
        stub = self._bodied_stub(store, slug="a26aqd", doi=self.TARGET_DOI)
        pdf = tmp_path / "a26aqd.pdf"
        sha = self._real_pdf(
            pdf, f"{self.TARGET_TITLE} … https://doi.org/{self.TARGET_DOI}"
        )
        paper = self._companion_paper(sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id, printable_only=True),
                store=store,
            )
        assert result is not None
        assert result.inserted is False
        assert result.ref_id == stub.id
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT pdf_sha256, pdf_role FROM refs WHERE ref_id=%s",
                (stub.id,),
            ).fetchone()
        assert row == (sha, "main")
        assert self._n_paper_refs(store) == 1
        events = self._ingest_events(store, stub.id)
        assert [e for e, _ in events] == ["attach_doi_overridden"]
        payload = events[0][1]
        assert payload["extracted_doi"] == self.BOGUS_DOI
        assert payload["target_doi"] == self.TARGET_DOI

    def test_mismatched_text_refuses_and_never_mints(self, store, tmp_path: Path):
        """A companion that is genuinely not the target's paper: refuse the
        attach, journal it, mint nothing."""
        stub = self._bodied_stub(store, slug="a26aqd", doi=self.TARGET_DOI)
        pdf = tmp_path / "a26aqd.pdf"
        sha = self._real_pdf(
            pdf,
            "Photonic bandgap crystals for integrated optics — a thesis "
            "about an entirely unrelated subject",
        )
        paper = self._companion_paper(sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id, printable_only=True),
                store=store,
            )
        assert result is not None
        assert result.inserted is False
        assert result.ref_id == stub.id
        assert result.cite_key == ""  # parks under duplicates/, not corpus
        assert self._n_paper_refs(store) == 1
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT pdf_sha256 FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()
        assert row[0] is None
        events = self._ingest_events(store, stub.id)
        assert [e for e, _ in events] == ["attach_refused"]
        assert events[0][1]["extracted_doi"] == self.BOGUS_DOI

    def test_embedded_doi_owned_elsewhere_does_not_steal_attach(
        self, store, tmp_path: Path
    ):
        """The bogus embedded DOI can name a real ref — a printable_only
        ingest must not probe it into attaching to that ref."""
        owner = store.insert_ref(
            kind="paper", slug="mimet18", title="Xylenol orange LAMP"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', %s, 'manual')",
                (owner.id, self.BOGUS_DOI),
            )
            conn.commit()
        stub = self._bodied_stub(store, slug="a26aqd", doi=self.TARGET_DOI)
        pdf = tmp_path / "a26aqd.pdf"
        sha = self._real_pdf(
            pdf, f"{self.TARGET_TITLE} … https://doi.org/{self.TARGET_DOI}"
        )
        paper = self._companion_paper(sha)
        with patch("precis.ingest.pipeline.extract_paper", return_value=paper):
            result = precis_add(
                PdfInput(pdf_path=pdf, fold_ref_id=stub.id, printable_only=True),
                store=store,
            )
        assert result is not None and result.ref_id == stub.id
        with store.pool.connection() as conn:
            target_sha = conn.execute(
                "SELECT pdf_sha256 FROM refs WHERE ref_id=%s", (stub.id,)
            ).fetchone()[0]
            owner_sha = conn.execute(
                "SELECT pdf_sha256 FROM refs WHERE ref_id=%s", (owner.id,)
            ).fetchone()[0]
            sha_owner = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind='pdf_sha256' AND id_value=%s",
                (sha,),
            ).fetchone()[0]
        assert target_sha == sha
        assert owner_sha is None
        assert sha_owner == stub.id

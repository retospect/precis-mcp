"""Tests for ``precis.ingest.pres_photos`` — photo batch → kind='pres'
(gr690256).

Families:

- pure unit tests over the pHash/burst-dedup mechanics (deterministic
  :class:`TalkPhoto` rows for the dedup core; real PIL images for the
  hash/sharpness readers);
- assemble/extract tests with the Marker/Surya leg stubbed out — the
  OCR model is never loaded in tests;
- reference-harvest tests with an injected Crossref ``fetch``;
- DB-bound write/ingest tests over ``write_pres`` + ``precis_add``
  (skipped without postgres, same as ``test_pres``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

from precis.ingest.add import IngestResult, TalkPhotosInput, precis_add
from precis.ingest.pres import PHOTO_BATCH_SOURCE, PresSlide, PresToWrite, write_pres
from precis.ingest.pres_photos import (
    PHASH_HAMMING_MAX,
    TalkPdf,
    TalkPhoto,
    assemble_talk_pdf,
    candidate_citations,
    collect_talk_photos,
    dedupe_burst,
    extract_talk_photos,
    hamming,
    harvest_slide_references,
    laplacian_sharpness,
    phash_image,
    prepare_talk_pdf,
    record_slide_references,
    retry_slide_references,
)
from precis.store import Store


def _photo(path: Path, phash: int = 0, sharpness: float = 1.0) -> TalkPhoto:
    return TalkPhoto(
        path=path,
        taken_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
        phash=phash,
        sharpness=sharpness,
    )


def _slide_image_file(path: Path, *, dark_at: tuple[int, int] = (40, 40)) -> Path:
    """A 200×120 'slide': light field + one dark rectangle. ``dark_at``
    moves the rectangle so distinct slides hash far apart."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (200, 120), (235, 235, 230))
    draw = ImageDraw.Draw(img)
    x, y = dark_at
    draw.rectangle([x, y, x + 40, y + 30], fill=(20, 20, 30))
    img.save(path, format="JPEG", quality=92)
    return path


# ---------------------------------------------------------------------------
# pHash / sharpness readers
# ---------------------------------------------------------------------------


def test_inbox_submits_only_completed_talk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from watchdog.events import FileCreatedEvent

    from precis.cli.watch import _PdfHandler

    folder = tmp_path / "talk-photos" / "conference-talk"
    folder.mkdir(parents=True)
    pdf = folder / "generated-photos.pdf"
    pdf.touch()
    marker = folder / ".ready"
    marker.touch()
    store = cast(Store, Mock(spec=Store))
    cast(Mock, store.get_ref).return_value = Mock(
        meta={"source": PHOTO_BATCH_SOURCE, "slide_references_complete": True}
    )
    add = Mock(
        return_value=IngestResult(
            ref_id=1,
            inserted=True,
            paper_id="",
            pub_id=None,
            cite_key="conference-talk",
            pdf_sha256=None,
            content_hash=None,
            chunks_written=1,
            identifiers={},
            kind="pres",
        )
    )
    monkeypatch.setattr("precis.cli.watch.precis_add", add)
    watcher = _PdfHandler(
        watch_dir=tmp_path,
        corpus_dir=tmp_path,
        corpus_pres_dir=tmp_path,
        errors_dir=tmp_path,
        duplicates_dir=tmp_path,
        store=store,
        debounce=0,
        user="",
    )
    watcher.on_created(FileCreatedEvent(str(pdf)))
    add.assert_not_called()

    watcher.backfill()
    assert not marker.exists()
    marker.touch()
    watcher.on_created(FileCreatedEvent(str(marker)))
    assert not marker.exists()
    assert add.call_count == 2
    add.assert_called_with(
        TalkPhotosInput(photos_dir=folder),
        store=store,
        marker_timeout_s=watcher.marker_timeout_s,
    )


class TestPhash:
    def test_identical_image_zero_distance(self, tmp_path: Path) -> None:
        p = _slide_image_file(tmp_path / "a.jpg")
        assert hamming(phash_image(p), phash_image(p)) == 0

    def test_distinct_slides_far(self, tmp_path: Path) -> None:
        a = _slide_image_file(tmp_path / "a.jpg", dark_at=(20, 10))
        b = _slide_image_file(tmp_path / "b.jpg", dark_at=(140, 80))
        assert hamming(phash_image(a), phash_image(b)) > PHASH_HAMMING_MAX

    def test_mild_variant_still_close(self, tmp_path: Path) -> None:
        """A re-shot frame (slight blur/crop) stays within the burst band."""
        from PIL import Image, ImageFilter

        a = _slide_image_file(tmp_path / "a.jpg")
        with Image.open(a) as img:
            img.filter(ImageFilter.GaussianBlur(1.2)).save(
                tmp_path / "b.jpg", format="JPEG", quality=85
            )
        b = tmp_path / "b.jpg"
        assert hamming(phash_image(a), phash_image(b)) <= PHASH_HAMMING_MAX

    def test_blur_drops_sharpness(self, tmp_path: Path) -> None:
        from PIL import Image, ImageFilter

        a = _slide_image_file(tmp_path / "a.jpg")
        with Image.open(a) as img:
            img.filter(ImageFilter.GaussianBlur(2.5)).save(
                tmp_path / "b.jpg", format="JPEG"
            )
        assert laplacian_sharpness(tmp_path / "b.jpg") < laplacian_sharpness(a)


# ---------------------------------------------------------------------------
# Burst dedup — deterministic frames, no image IO
# ---------------------------------------------------------------------------


class TestDedupeBurst:
    def test_empty(self) -> None:
        assert dedupe_burst([]) == []

    def test_no_duplicates_all_kept(self, tmp_path: Path) -> None:
        frames = [
            _photo(tmp_path / "a.jpg", phash=0),
            _photo(tmp_path / "b.jpg", phash=0b1111111 << 20),
            _photo(tmp_path / "c.jpg", phash=0b1111111 << 40),
        ]
        assert dedupe_burst(frames) == frames

    def test_duplicate_within_band_dropped(self, tmp_path: Path) -> None:
        a = _photo(tmp_path / "a.jpg", phash=0, sharpness=100)
        dup = _photo(tmp_path / "b.jpg", phash=3, sharpness=50)  # 2 bits off
        kept = dedupe_burst([a, dup])
        assert kept == [a]

    def test_sharper_burst_frame_wins_position(self, tmp_path: Path) -> None:
        """Two frames of one slide: the sharper replaces the first in its
        slot, preserving slide order."""
        a = _photo(tmp_path / "a.jpg", phash=0, sharpness=50)
        sharper = _photo(tmp_path / "b.jpg", phash=2, sharpness=200)
        c = _photo(tmp_path / "c.jpg", phash=0b1111111 << 20, sharpness=80)
        kept = dedupe_burst([a, sharper, c])
        assert kept == [sharper, c]

    def test_compares_against_previous_kept(self, tmp_path: Path) -> None:
        """Chain: each frame is compared to the previous *kept* frame, so
        a slow drift of near-dupes still collapses onto one slide."""
        a = _photo(tmp_path / "a.jpg", phash=0b0000, sharpness=10)
        b = _photo(tmp_path / "b.jpg", phash=0b0110, sharpness=20)  # 2 bits
        c = _photo(tmp_path / "c.jpg", phash=0b0111, sharpness=30)  # 2 vs b
        kept = dedupe_burst([a, b, c])
        assert kept == [c]

    def test_boundary_distance_kept(self, tmp_path: Path) -> None:
        a = _photo(tmp_path / "a.jpg", phash=0)
        far = _photo(
            tmp_path / "b.jpg", phash=(1 << (PHASH_HAMMING_MAX + 1)) - 1
        )  # 7 bits set
        assert dedupe_burst([a, far]) == [a, far]


# ---------------------------------------------------------------------------
# Collect / assemble / prepare
# ---------------------------------------------------------------------------


class TestCollectAndAssemble:
    def test_collect_skips_non_images_and_unreadable(self, tmp_path: Path) -> None:
        _slide_image_file(tmp_path / "one.jpg")
        _slide_image_file(tmp_path / "two.png", dark_at=(120, 60))
        (tmp_path / "notes.txt").write_text("not a photo", encoding="utf-8")
        (tmp_path / "broken.jpg").write_bytes(b"not jpeg bytes")
        photos = collect_talk_photos(tmp_path)
        assert [p.path.name for p in photos] == ["one.jpg", "two.png"]

    def test_collect_dir_missing_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="not found"):
            collect_talk_photos(tmp_path / "nope")

    def test_assemble_one_page_per_photo(self, tmp_path: Path) -> None:
        photos = [
            _photo(_slide_image_file(tmp_path / f"{i}.jpg", dark_at=(i * 30, 40)))
            for i in range(3)
        ]
        out = assemble_talk_pdf(photos, tmp_path / "talk.pdf")
        import fitz

        with fitz.open(str(out)) as doc:
            assert doc.page_count == 3

    def test_prepare_writes_pdf_inside_batch_dir(self, tmp_path: Path) -> None:
        for i in range(2):
            _slide_image_file(tmp_path / f"p{i}.jpg", dark_at=(i * 60, 30))
        talk = prepare_talk_pdf(tmp_path)
        assert talk.pdf_path.parent == tmp_path
        assert talk.pdf_path.name.endswith("-photos.pdf")
        assert len(talk.kept) == 2
        original = talk.pdf_path.read_bytes()
        assert prepare_talk_pdf(tmp_path).pdf_path == talk.pdf_path
        _slide_image_file(tmp_path / "p2.jpg", dark_at=(140, 80))
        revised = prepare_talk_pdf(tmp_path)
        assert revised.pdf_path != talk.pdf_path
        assert talk.pdf_path.read_bytes() == original


# ---------------------------------------------------------------------------
# extract_talk_photos — Marker leg stubbed
# ---------------------------------------------------------------------------


def _stub_ocr(pages: dict[int, str]) -> Callable[..., dict[int, str]]:
    def read_pages(
        pdf_path: Path, slug: str, *, marker_timeout_s: float | None = None
    ) -> dict[int, str]:
        return dict(pages)

    return read_pages


class TestExtractTalkPhotos:
    def test_marker_merge_keeps_headings_and_citations_on_source_slides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PIL import Image

        from precis.ingest import marker
        from precis.ingest.pres_photos import _slide_texts_via_marker

        citation = "Fig. 1: Phys. Rev. Lett. 104, 12345 (2010)"
        formula = r"\frac{\partial \psi}{\partial t} = \nabla^2 \psi"
        separator = marker._MARKER_PAGE_SEPARATOR
        markdown = (
            f"{{0}}{separator}\n\n"
            f"# Measurements\n\n$${formula}$$\n\n# End of measurements\n\n"
            "![Panel](panel.png)\n\n"
            f"{{1}}{separator}\n\n{citation}"
        )
        blocks = marker._parse_marker_markdown(
            markdown,
            {"panel.png": Image.new("RGB", (8, 8))},
            {},
            "talk",
            same_page_captions=True,
        )
        assert any(block["type"] == "equation" for block in blocks)
        assert any(block["type"] == "figure" and block["page"] == 0 for block in blocks)
        monkeypatch.setattr(marker, "_marker_extract", Mock(return_value=blocks))
        monkeypatch.setattr(marker, "_release_marker_caches", Mock())

        assert _slide_texts_via_marker(tmp_path / "talk.pdf", "talk") == {
            0: (
                "Measurements\n\n[Equation in slide photo]\n\n"
                "End of measurements\n\nPanel"
            ),
            1: citation,
        }

    def _make_talk(self, tmp_path: Path, n: int = 2) -> TalkPdf:
        for i in range(n):
            _slide_image_file(tmp_path / f"s{i}.jpg", dark_at=(i * 50, 20))
        return prepare_talk_pdf(tmp_path)

    def test_ocr_text_lands_on_slides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        talk = self._make_talk(tmp_path)
        monkeypatch.setattr(
            "precis.ingest.pres_photos._slide_texts_via_marker",
            _stub_ocr({0: "Band structure\n- dispersions", 1: "Refs\nSmith et al."}),
        )
        pres = extract_talk_photos(talk, slug_hint="2026-11-conf-talk")
        assert pres.slug == "2026-11-conf-talk"
        assert len(pres.slides) == 2
        assert pres.slides[0].slide_title == "Band structure"
        assert "dispersions" in pres.slides[0].text
        assert pres.meta["source"] == "photo-batch"
        assert pres.meta["photos_kept"] == 2
        assert pres.meta["image_only_pages"] == 0

    def test_slide_meta_marks_ocr_source_and_uncleared_figure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.utils.figure_clearance import figure_status

        talk = self._make_talk(tmp_path, n=1)
        monkeypatch.setattr(
            "precis.ingest.pres_photos._slide_texts_via_marker",
            _stub_ocr({0: "A slide"}),
        )
        pres = extract_talk_photos(talk)
        slide = pres.slides[0]
        assert slide.meta["source"] == "slide-ocr"
        cleared, reason = figure_status(slide.meta["figure"])
        assert cleared is False and "third-party" in reason
        # The photo is always attached — the degrade path.
        assert slide.image_base64 and slide.image_mime == "image/jpeg"

    def test_ocr_failure_aborts_extract(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Marker failure must not yield a committable textless deck:
        the exception propagates so nothing is written and a batch
        resubmission retries OCR (gr690256 review)."""
        talk = self._make_talk(tmp_path, n=1)

        def _boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("marker wedged")

        monkeypatch.setattr("precis.ingest.pres_photos._slide_texts_via_marker", _boom)
        with pytest.raises(RuntimeError, match="marker wedged"):
            extract_talk_photos(talk)

    def test_marker_fitz_fallback_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Marker wedge surfaces inside ``extract_blocks_marker`` as its
        fitz fallback, which can never read an image-only photo page —
        the fallback flag must fail the OCR leg, not pass for empty
        slides."""
        from precis.ingest import marker
        from precis.ingest.pres_photos import _slide_texts_via_marker

        talk = self._make_talk(tmp_path, n=1)

        def _boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("marker wedged")

        monkeypatch.setattr(marker, "_marker_extract", _boom)
        with pytest.raises(RuntimeError, match="slide OCR unavailable"):
            _slide_texts_via_marker(talk.pdf_path, "talk")

    def test_no_ocr_skips_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        talk = self._make_talk(tmp_path, n=1)

        def _called(*a: Any, **k: Any) -> None:  # pragma: no cover - should not run
            raise AssertionError("OCR leg ran with ocr=False")

        monkeypatch.setattr(
            "precis.ingest.pres_photos._slide_texts_via_marker", _called
        )
        pres = extract_talk_photos(talk, ocr=False)
        assert pres.slides[0].text == ""
        assert pres.slides[0].meta["source"] == "slide-photo"

    def test_slug_defaults_from_batch_and_capture_month(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        talk = self._make_talk(tmp_path, n=1)
        monkeypatch.setattr(
            "precis.ingest.pres_photos._slide_texts_via_marker", _stub_ocr({})
        )
        pres = extract_talk_photos(talk)
        # mtime month (test runs now) + kebabbed folder name.
        from precis.ingest.pres import kebab_slug

        assert pres.slug.endswith(f"-{kebab_slug(tmp_path.name)}")


# ---------------------------------------------------------------------------
# Citation candidates + Crossref harvest
# ---------------------------------------------------------------------------


class TestCandidateCitations:
    def test_journal_shape(self) -> None:
        text = "Intro\nPhys. Rev. Lett. 104, 12345 (2010)\nMore text"
        assert candidate_citations(text) == ["Phys. Rev. Lett. 104, 12345 (2010)"]

    def test_author_et_al_shape(self) -> None:
        text = "Smith et al., Nature Materials 23, 441 (2024)"
        assert candidate_citations(text) == [
            "Smith et al., Nature Materials 23, 441 (2024)"
        ]

    def test_year_only_line_rejected(self) -> None:
        assert candidate_citations("Talk given in 2024") == []

    def test_too_short_rejected(self) -> None:
        assert candidate_citations("PRL 1,2 (2010)") == []


def _crossref_item(doi: str = "10.1103/physrevlett.104.12345") -> dict[str, Any]:
    return {
        "DOI": doi,
        "title": ["A resolved title"],
        "author": [{"family": "Smith"}],
        "issued": {"date-parts": [[2010]]},
        "container-title": ["Physical Review Letters"],
        "short-container-title": ["Phys. Rev. Lett."],
        "volume": "104",
        "page": "12345",
        "score": 88.0,
    }


class TestHarvest:
    def test_unambiguous_hit_resolves(self) -> None:
        slides = [
            PresSlide(
                pos=0,
                text="Refs\nPhys. Rev. Lett. 104, 12345 (2010)\n",
                slide_title="Refs",
                page=0,
            )
        ]

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            return [_crossref_item()]

        refs = harvest_slide_references(slides, fetch=fetch)
        assert len(refs) == 1
        assert refs[0].doi == "10.1103/physrevlett.104.12345"
        assert refs[0].slide == 0

    def test_author_prefix_still_resolves(self) -> None:
        """A matching surname disambiguates otherwise identical candidates."""
        slides = [
            PresSlide(
                pos=1,
                text="**Fig. 1:** J. Smith et al., Phys. Rev. Lett. 104, 12345 (2010)",
                slide_title="S2",
                page=1,
            )
        ]

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            wrong = _crossref_item("10.1103/wrong")
            wrong["author"] = [{"family": "Jones"}]
            assert citation == "Phys. Rev. Lett. 104, 12345 (2010)"
            return [wrong, _crossref_item()]

        refs = harvest_slide_references(slides, fetch=fetch)
        assert len(refs) == 1
        assert refs[0].doi == "10.1103/physrevlett.104.12345"
        assert "et al" in refs[0].citation

    def test_conflicting_first_author_rejects_only_hit(self) -> None:
        slide = PresSlide(
            pos=0,
            text="Jones et al., Phys. Rev. Lett. 104, 12345 (2010)",
            slide_title="References",
            page=0,
        )

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            return [_crossref_item()]

        assert harvest_slide_references([slide], fetch=fetch) == []

    def test_fig_label_prefix_still_resolves(self) -> None:
        """A figure-caption label ('Fig. 1: …') is normalised away for the
        Crossref query — otherwise 'fig' becomes a required journal word
        and the correct DOI is rejected. The record keeps the raw line."""
        slides = [
            PresSlide(
                pos=0,
                text="Fig. 1: Phys. Rev. Lett. 104, 12345 (2010)",
                slide_title="x",
                page=0,
            )
        ]

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            assert "fig" not in citation.lower().split()
            return [_crossref_item()]

        refs = harvest_slide_references(slides, fetch=fetch)
        assert len(refs) == 1
        assert refs[0].doi == "10.1103/physrevlett.104.12345"
        assert refs[0].citation.startswith("Fig. 1:")

    def test_marker_caption_forms_still_resolve(self) -> None:
        """Marker keeps markdown caption forms — '**Fig. 1** …' and
        '**Fig. 2:** …' must not leave 'Fig. N' in the journal match.
        The record keeps the original citation line and its slide."""
        slides = [
            PresSlide(
                pos=0,
                text="**Fig. 1** Phys. Rev. Lett. 104, 12345 (2010)",
                slide_title="x",
                page=0,
            ),
            PresSlide(
                pos=1,
                text="**Fig. 2:** Phys. Rev. Lett. 104, 12345 (2010)",
                slide_title="x",
                page=1,
            ),
        ]
        queries: list[str] = []

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            queries.append(citation)
            assert "fig" not in citation.lower()
            return [_crossref_item()]

        refs = harvest_slide_references(slides, fetch=fetch)
        assert len(queries) == 2  # both caption forms reached Crossref
        assert len(refs) == 1  # same DOI dedupes
        assert refs[0].doi == "10.1103/physrevlett.104.12345"
        assert refs[0].slide == 0
        assert refs[0].citation == "**Fig. 1** Phys. Rev. Lett. 104, 12345 (2010)"

    def test_ambiguous_candidates_kept_out(self) -> None:
        slides = [
            PresSlide(
                pos=0,
                text="Phys. Rev. Lett. 104, 12345 (2010)",
                slide_title="x",
                page=0,
            )
        ]
        # Two equally-confident candidates -> pick_unambiguous returns None.
        item = _crossref_item()

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            return [item, dict(item)]

        assert harvest_slide_references(slides, fetch=fetch) == []

    def test_dedupes_on_doi(self) -> None:
        slide = PresSlide(
            pos=0,
            text=(
                "Phys. Rev. Lett. 104, 12345 (2010)\nPhys. Rev. Lett. 104, 12345 (2010)"
            ),
            slide_title="x",
            page=0,
        )

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            return [_crossref_item()]

        refs = harvest_slide_references([slide], fetch=fetch)
        assert len(refs) == 1


class TestRetryHarvest:
    def test_tolerates_put_slides_without_slide_meta(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Slides appended/replaced through ``PresentationHandler.put``
        carry no ``slide_title``/``page`` chunk meta — the retry must
        rebuild PresSlides from the ord instead of failing before
        Crossref is reached."""
        from precis.store.types import ChunkRow, Ref

        ref = Ref(
            id=7,
            kind="pres",
            slug="talk",
            title="Talk",
            provider="local",
            meta={"source": PHOTO_BATCH_SOURCE},
            created_at=datetime(2026, 11, 20, tzinfo=UTC),
            updated_at=datetime(2026, 11, 20, tzinfo=UTC),
            retired_at=None,
        )
        chunk = ChunkRow(
            id=11,
            ref_id=7,
            ord=0,
            slug=None,
            text="Phys. Rev. Lett. 104, 12345 (2010)",
            token_count=None,
            embedding=None,
            density=None,
            meta={"chunk_kind": "pres_slide"},
            created_at=datetime(2026, 11, 20, tzinfo=UTC),
            updated_at=datetime(2026, 11, 20, tzinfo=UTC),
            chunk_kind="pres_slide",
        )
        store = Mock(spec=Store)
        store.get_ref.return_value = ref
        store.chunks.list_chunks_for_ref_by_kind.return_value = [chunk]
        captured: list[list[PresSlide]] = []
        monkeypatch.setattr(
            "precis.ingest.pres_photos.record_slide_references",
            lambda store, ref_id, slides, **kw: captured.append(slides),
        )
        retry_slide_references(cast(Store, store), 7)
        assert len(captured) == 1
        assert captured[0][0].pos == 0
        assert captured[0][0].text == chunk.text

    def test_skips_non_photo_and_completed_refs(self) -> None:
        """The retry only resumes an unfinished photo-batch harvest."""
        from precis.store.types import Ref

        def ref_with(meta: dict[str, Any]) -> Ref:
            return Ref(
                id=7,
                kind="pres",
                slug="talk",
                title="Talk",
                provider="local",
                meta=meta,
                created_at=datetime(2026, 11, 20, tzinfo=UTC),
                updated_at=datetime(2026, 11, 20, tzinfo=UTC),
                retired_at=None,
            )

        for meta in (
            {},
            {"source": PHOTO_BATCH_SOURCE, "slide_references_complete": True},
        ):
            store = Mock(spec=Store)
            store.get_ref.return_value = ref_with(meta)
            retry_slide_references(cast(Store, store), 7)
            store.chunks.list_chunks_for_ref_by_kind.assert_not_called()


# ---------------------------------------------------------------------------
# DB-bound — write_pres meta merge + full ingest + record
# ---------------------------------------------------------------------------


class TestWritePresSlideMeta:
    def test_slide_meta_merges_into_chunk_meta(self, store: Store) -> None:
        pres = PresToWrite(
            slug="2026-11-meta-deck",
            title="t",
            pdf_sha256="c" * 64,
            slides=[
                PresSlide(
                    pos=0,
                    text="body",
                    slide_title="t",
                    page=0,
                    meta={"source": "slide-ocr", "figure": {"origin": "third_party"}},
                )
            ],
        )
        with store.pool.connection() as conn:
            result = write_pres(pres, conn=conn)
            conn.commit()
            row = conn.execute(
                "SELECT meta FROM chunks WHERE ref_id = %s", (result.ref_id,)
            ).fetchone()
        assert row is not None
        meta = row[0]
        assert meta["source"] == "slide-ocr"
        assert meta["figure"]["origin"] == "third_party"
        # Writer-owned keys always win over a producer's meta.
        assert meta["chunk_kind"] == "pres_slide"


class TestTalkPhotosIngest:
    def test_folder_to_pres(
        self, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A folder of photos → one pres ref with per-slide chunks; a
        re-run on the same folder hits the assembled-PDF sha probe."""
        for i in range(3):
            _slide_image_file(tmp_path / f"IMG_000{i}.jpg", dark_at=(i * 50, 15))
        monkeypatch.setattr(
            "precis.ingest.pres_photos._slide_texts_via_marker",
            _stub_ocr({0: "Opening slide", 1: "Middle", 2: "References"}),
        )
        result = precis_add(
            TalkPhotosInput(photos_dir=tmp_path, slug_hint="2026-11-conf"),
            store=store,
        )
        assert result is not None and result.inserted is True
        assert result.kind == "pres" and result.chunks_written == 3

        with store.pool.connection() as conn:
            ref = conn.execute(
                "SELECT kind, meta FROM refs WHERE ref_id = %s", (result.ref_id,)
            ).fetchone()
            assert ref is not None and ref[0] == "pres"
            assert ref[1]["source"] == "photo-batch"
            assert ref[1]["slide_references_complete"] is True
            metas = conn.execute(
                "SELECT meta FROM chunks WHERE ref_id = %s ORDER BY ord",
                (result.ref_id,),
            ).fetchall()
            assert all(m[0]["source"] == "slide-ocr" for m in metas)
            assert all(m[0]["figure"]["origin"] == "third_party" for m in metas)

        # Idempotent: same folder, same assembled bytes → no new ref.
        again = precis_add(TalkPhotosInput(photos_dir=tmp_path), store=store)
        assert again is not None and again.inserted is False
        assert again.ref_id == result.ref_id

        from precis.dispatch import Hub
        from precis.errors import BadInput, Unsupported
        from precis.handlers.presentation import PresentationHandler
        from precis.workers.job_types.pres_reextract import reextract

        handler = PresentationHandler(hub=Hub(store=store))
        handle = f"pr{result.ref_id}"
        overview = handler.get(id=handle).body
        assert "pdf: private slide photos" in overview
        assert "pdf_link" not in overview
        with pytest.raises(Unsupported, match="private slide photos"):
            handler.get(id=handle, view="pdf_link")
        with pytest.raises(Unsupported, match="fitz refresh"):
            handler.edit(id=handle, args={"reextract": True})
        with pytest.raises(BadInput, match="photo-batch provenance"):
            handler.edit(id=handle, meta={"source": None})
        with pytest.raises(BadInput, match="photo-batch provenance"):
            handler.edit(id=handle, meta={"source": "ordinary-pdf"})

        assert result.pdf_sha256 is not None
        refresh = reextract(store, result.ref_id, pdf_sha256=result.pdf_sha256)
        assert refresh["status"] == "failed"
        assert "photo slides" in refresh["reason"]
        ref_after = store.fetch_refs_by_ids([result.ref_id])[result.ref_id]
        assert ref_after.meta["source"] == PHOTO_BATCH_SOURCE
        with store.pool.connection() as conn:
            after = conn.execute(
                "SELECT meta FROM chunks WHERE ref_id = %s ORDER BY ord",
                (result.ref_id,),
            ).fetchall()
        assert after == metas

    def test_marker_failure_commits_nothing_and_resubmission_retries_ocr(
        self, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr690256 review: a Marker failure must not commit empty slides
        or stamp the reference harvest complete, and a same-batch
        resubmission must retry OCR."""
        _slide_image_file(tmp_path / "slide.jpg")
        ocr = Mock(side_effect=RuntimeError("marker wedged"))
        monkeypatch.setattr("precis.ingest.pres_photos._slide_texts_via_marker", ocr)

        batch = TalkPhotosInput(photos_dir=tmp_path)
        with pytest.raises(RuntimeError, match="marker wedged"):
            precis_add(batch, store=store)
        with store.pool.connection() as conn:
            assert conn.execute(
                "SELECT count(*) FROM refs WHERE kind = 'pres'"
            ).fetchone() == (0,)

        ocr.side_effect = None
        ocr.return_value = {0: "Recovered OCR"}
        again = precis_add(batch, store=store)
        assert again is not None and again.inserted
        assert ocr.call_count == 2
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s AND ord = 0",
                (again.ref_id,),
            ).fetchone()
            assert row is not None and "Recovered OCR" in row[0]
            meta = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s", (again.ref_id,)
            ).fetchone()
            assert meta is not None
            assert meta[0]["slide_references_complete"] is True

    def test_reextract_checks_photo_source_under_lock(
        self, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.workers.job_types import pres_reextract

        sha = "e" * 64
        slide = PresSlide(pos=0, text="Recovered OCR", slide_title="Opening", page=0)
        with store.pool.connection() as conn:
            result = write_pres(
                PresToWrite(
                    slug="lock-test", title="Lock test", pdf_sha256=sha, slides=[slide]
                ),
                conn=conn,
            )
            conn.commit()

        path = tmp_path / "slides.pdf"
        monkeypatch.setattr(
            pres_reextract, "resolve_local_pdf", Mock(return_value=path)
        )

        def extract(
            pdf_path: Path, *, slug_hint: str | None, title_hint: str
        ) -> PresToWrite:
            assert pdf_path == path
            assert slug_hint == result.slug
            assert title_hint == "Lock test"
            # Commit the provenance change after the worker's first read and
            # before it locks the row to replace the body.
            with store.tx() as conn:
                store.update_ref(
                    result.ref_id, meta_patch={"source": PHOTO_BATCH_SOURCE}, conn=conn
                )
            return PresToWrite(
                slug=slug_hint,
                title=title_hint,
                pdf_sha256=sha,
                meta={"image_only_pages": 1},
            )

        monkeypatch.setattr(pres_reextract, "extract_pres", extract)
        refresh = pres_reextract.reextract(store, result.ref_id, pdf_sha256=sha)
        assert refresh["status"] == "failed"
        assert "source became a photo batch" in refresh["reason"]
        with store.pool.connection() as conn:
            assert conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s", (result.ref_id,)
            ).fetchall() == [(slide.text,)]

    def test_record_links_held_dois(self, store: Store) -> None:
        """record_slide_references stamps meta.references and mints a
        ``cites`` link when the DOI is already held."""
        pres = PresToWrite(
            slug="2026-11-ref-deck",
            title="t",
            pdf_sha256="d" * 64,
            slides=[
                PresSlide(
                    pos=0,
                    text="Phys. Rev. Lett. 104, 12345 (2010)",
                    slide_title="Refs",
                    page=0,
                )
            ],
        )
        with store.pool.connection() as conn:
            pres_result = write_pres(pres, conn=conn)
            paper = conn.execute(
                "INSERT INTO refs (kind, title, set_by) "
                "VALUES ('paper', 'held paper', 'system') RETURNING ref_id"
            ).fetchone()
            assert paper is not None
            conn.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
                "VALUES ('doi', %s, %s, 'embedded')",
                ("10.1103/physrevlett.104.12345", paper[0]),
            )
            conn.commit()

        def fetch(citation: str, mailto: str) -> list[dict[str, Any]]:
            return [_crossref_item()]

        resolved = record_slide_references(
            store, pres_result.ref_id, pres.slides, fetch=fetch
        )
        assert len(resolved) == 1

        with store.pool.connection() as conn:
            meta = conn.execute(
                "SELECT meta->'references' FROM refs WHERE ref_id = %s",
                (pres_result.ref_id,),
            ).fetchone()
            assert meta is not None
            assert meta[0][0]["doi"] == "10.1103/physrevlett.104.12345"
            assert meta[0][0]["held_ref_id"] == paper[0]
            link = conn.execute(
                "SELECT relation, src_ref_id, dst_ref_id, meta FROM links "
                "WHERE src_ref_id = %s AND dst_ref_id = %s",
                (pres_result.ref_id, paper[0]),
            ).fetchone()
            assert link is not None
            assert link[0] == "cites"
            assert link[3]["source"] == "pres-photos"

    def test_inbox_retries_crossref_from_persisted_slides(
        self, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from httpx import Request, Response
        from watchdog.events import FileCreatedEvent

        from precis.cli.watch import _PdfHandler
        from precis.ingest import crossref_citation

        folder = tmp_path / "talk-photos" / "conference-talk"
        folder.mkdir(parents=True)
        _slide_image_file(folder / "slide.jpg")
        marker = folder / ".ready"
        marker.touch()
        ocr = Mock(return_value={0: "Refs\nPhys. Rev. Lett. 104, 12345 (2010)"})
        monkeypatch.setattr("precis.ingest.pres_photos._slide_texts_via_marker", ocr)
        request = Request("GET", "https://api.crossref.org/works")
        crossref = Mock(
            side_effect=[
                Response(503, request=request),
                Response(
                    200,
                    request=request,
                    json={"message": {"items": [_crossref_item()]}},
                ),
            ]
        )
        monkeypatch.setattr(crossref_citation, "with_backoff", crossref)
        with store.pool.connection() as conn:
            paper = conn.execute(
                "INSERT INTO refs (kind, title, set_by) "
                "VALUES ('paper', 'held paper', 'system') RETURNING ref_id"
            ).fetchone()
            assert paper is not None
            doi = "10.1103/physrevlett.104.12345"
            conn.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
                "VALUES ('doi', %s, %s, 'embedded')",
                (doi, paper[0]),
            )
            conn.commit()

        outcomes: list[IngestResult | None] = []

        def add(input: TalkPhotosInput, **kwargs: Any) -> IngestResult | None:
            result = precis_add(input, **kwargs)
            outcomes.append(result)
            return result

        monkeypatch.setattr("precis.cli.watch.precis_add", add)
        watcher = _PdfHandler(
            watch_dir=tmp_path,
            corpus_dir=tmp_path,
            corpus_pres_dir=tmp_path,
            errors_dir=tmp_path,
            duplicates_dir=tmp_path,
            store=store,
            debounce=0,
            user="",
        )
        watcher.on_created(FileCreatedEvent(str(marker)))
        assert marker.exists()
        (first,) = outcomes
        assert first is not None and first.inserted
        ref = store.get_ref(kind="pres", id=first.ref_id)
        assert ref is not None and not (ref.meta or {}).get("slide_references_complete")

        watcher.backfill()
        assert not marker.exists()
        watcher.backfill()
        assert len(outcomes) == 2
        again = outcomes[1]
        assert again is not None and not again.inserted
        assert again.ref_id == first.ref_id

        ocr.assert_called_once()
        assert crossref.call_count == 2
        ref = store.get_ref(kind="pres", id=first.ref_id)
        assert ref is not None and ref.meta is not None
        assert ref.meta["slide_references_complete"] is True
        assert [entry["doi"] for entry in ref.meta["references"]] == [doi]
        with store.pool.connection() as conn:
            assert conn.execute(
                "SELECT dst_ref_id FROM links WHERE src_ref_id = %s AND relation = 'cites'",
                (first.ref_id,),
            ).fetchall() == [(paper[0],)]

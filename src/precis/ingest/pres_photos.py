"""Phone-photo slide capture → ``kind='pres'`` pre-processing stage (gr690256).

Live-conference note-taking loses whatever only ever appeared on the
screen, and by-ear transcription mis-hears the citation details (a wrong
volume, a wrong year, a page that makes the DOI unresolvable). A photo of
the slide carries all of it — this module is the path from a folder of
phone photos to a ``kind='pres'`` record.

Shape (spec of 2026-11-19):

1. **Capture.** A photo batch is one directory of pre-rectified images
   (phone scan modes correct perspective on-device; OpenCV perspective
   correction is deliberately out of scope until un-rectified photos are
   a measured problem). Photos are ordered by EXIF ``DateTimeOriginal``
   with mtime as the fallback — EXIF survives a cloud-sync mtime reset,
   which is the normal push path.
2. **Burst dedup.** ``pdf_sha256`` cannot be the identity here: two
   frames of one slide differ in every byte, and burst shooting is the
   norm. Each frame gets a 64-bit perceptual hash (pHash, DCT over a
   32×32 greyscale thumbnail); a frame within
   :data:`PHASH_HAMMING_MAX` bits of the previous *kept* frame is a burst
   duplicate and dropped, and within a burst the sharpest frame wins
   (Laplacian variance — the usual difference between burst frames is
   focus shake).
3. **Assemble.** The kept frames become one PDF, one image per page, so
   the deck flows through the existing pres pipeline's shape — a
   :class:`~precis.ingest.pres.PresToWrite` written by
   :func:`~precis.ingest.pres.write_pres` with the same ``pdf_sha256``
   idempotency probe and slug policy.
4. **Extract.** The assembled PDF is image-only, so per-slide text comes
   from the existing Marker/Surya path
   (:func:`precis.ingest.marker.extract_blocks_marker`, run with
   ``kind='pres'`` so the chem-label gate retargets ``ChemicalBlock``
   regions to ``Equation`` — gr520327). ``paginate_output`` keeps Marker's
   physical page separators, so each block lands back on its own slide —
   the TOC-collapse that ruled Marker out for real decks
   (:mod:`precis.ingest.pres`) does not apply to per-page text here,
   because we never ask Marker where a slide boundary is: the page index
   *is* the slide index by construction. A slide whose text OCR fails
   keeps its photo as ``image_base64`` — the spec's "degrade to an image
   reference plus recovered text, never a silently wrong formula". A
   Marker failure itself (a wedge, a timeout, the fitz fallback that
   cannot read an image-only page) aborts the ingest before anything
   commits: no textless deck is written, the reference harvest stays
   unstamped, and resubmitting the batch retries OCR.
5. **Copyright.** Slides are the presenter's copyright and are often
   marked "do not photograph". Every stored photo therefore carries the
   figure-clearance payload (:mod:`precis.utils.figure_clearance`) at
   ``meta.figure = {"origin": "third_party"}`` — **un-cleared by
   default**, so anything that ever gates on clearance refuses it until
   an operator grants permission.
6. **References — the payoff.** Candidate citation strings
   ("Author et al., Journal vol, page (year)") are pulled from the OCR'd
   slide text and resolved through the existing Crossref bibliographic
   cascade (:func:`precis.ingest.crossref_citation.resolve_citation` +
   :func:`~precis.ingest.crossref_citation.pick_unambiguous`).
   Unambiguous hits land on ``refs.meta.references`` and mint
   ``cites`` links to already-held refs — replacing mis-heard citations
   with read ones.
7. **Retrieval discipline.** OCR'd slide text is embedded (it *is* the
   talk's searchable content) but every photo-derived slide chunk is
   stamped ``meta.source = "slide-ocr"`` so it stays identifiable and
   out of evidence-grade retrieval and nanopub grounding until precision
   is measured on a real conference — ``pres`` is already outside
   :data:`precis.taproot.hub.EVIDENCE_SRC_KINDS`, so evidence edges
   refuse photo slides by construction; the stamp keeps that visible.

The door is :func:`precis.ingest.add.precis_add` with
:class:`~precis.ingest.add.TalkPhotosInput`; the inbox watcher submits a batch when it sees
``talk-photos/<talk>/.ready`` after the photos have arrived.

Public surface:

* :class:`TalkPhoto` — one captured frame with hash/sharpness/timestamp.
* :class:`TalkPdf` — a deduped batch assembled into one PDF.
* :class:`SlideReference` — one Crossref-resolved citation off a slide.
* :func:`collect_talk_photos` — scan a folder of photos.
* :func:`dedupe_burst` — pHash burst collapse (keep sharpest).
* :func:`assemble_talk_pdf` — kept frames → one-image-per-page PDF.
* :func:`prepare_talk_pdf` — collect + dedupe + assemble in one step.
* :func:`extract_talk_photos` — ``TalkPdf`` → ``PresToWrite``.
* :func:`harvest_slide_references` — slide text → resolved DOIs.
* :func:`record_slide_references` — stamp meta + mint ``cites`` links.
* :func:`retry_slide_references` — resume the harvest on a batch
  re-submit after a Crossref outage left it incomplete.
"""

from __future__ import annotations

import base64
import io
import logging
import re
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from precis.identity import make_pdf_sha256
from precis.ingest.pres import (
    MIN_PRES_TEXT_CHARS,
    PHOTO_BATCH_SOURCE,
    PresSlide,
    PresToWrite,
    _slide_from_page_text,
    kebab_slug,
)

if TYPE_CHECKING:
    from precis.ingest.crossref_citation import Fetch
    from precis.store.store import Store
    from precis.store.types import ChunkRow

log = logging.getLogger(__name__)

#: Image extensions accepted into a talk batch (case-insensitive).
#: HEIC is absent on purpose: nothing in the dependency set decodes it,
#: so it is refused loudly rather than silently producing a blank slide.
PHOTO_EXTS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
)

#: Burst-dedup threshold: a frame within this Hamming distance of the
#: previous kept frame's pHash is the same slide re-shot (spec value).
PHASH_HAMMING_MAX = 6

#: ``meta.source`` stamped on every photo-derived slide chunk (see the
#: module docstring, retrieval-discipline point).
SLIDE_OCR_SOURCE = "slide-ocr"

#: Longest side of the assembled PDF's page box in points. The embedded
#: image stays full-resolution; the page size only shapes render DPI.
_PDF_PAGE_MAX_PT = 1600.0

#: Longest side of the stored per-slide ``image_base64`` thumbnail.
_SLIDE_IMAGE_MAX_PX = 1400


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TalkPhoto:
    """One captured frame.

    ``taken_at`` is EXIF ``DateTimeOriginal`` when present else the file
    mtime (always set, UTC). ``phash`` is the 64-bit perceptual hash;
    ``sharpness`` is the Laplacian variance used to pick a burst's best
    frame.
    """

    path: Path
    taken_at: datetime
    phash: int
    sharpness: float


@dataclass(frozen=True)
class TalkPdf:
    """A deduped photo batch assembled into one PDF — the object that
    flows through the pres pipeline."""

    pdf_path: Path
    kept: list[TalkPhoto] = field(default_factory=list)
    dropped: list[TalkPhoto] = field(default_factory=list)
    #: Human-ish batch name (the folder name) for slug/title defaults.
    name: str = ""


@dataclass(frozen=True)
class SlideReference:
    """One citation string read off a slide and Crossref-resolved to a
    DOI at full confidence (:func:`pick_unambiguous`)."""

    slide: int
    citation: str
    doi: str
    title: str


# ---------------------------------------------------------------------------
# Frame reading — pHash, sharpness, timestamp
# ---------------------------------------------------------------------------


def _cv2_gray(path: Path) -> Any:
    """Decode ``path`` to a greyscale cv2 array or raise ``ValueError``."""
    import cv2
    import numpy as np

    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE) if data.size else None
    if img is None:
        raise ValueError(f"undecodable image: {path}")
    return img


def phash_image(path: Path) -> int:
    """64-bit perceptual hash (DCT pHash) of the image at ``path``.

    32×32 greyscale thumbnail → 2-D DCT → the low-frequency 8×8 block →
    one bit per coefficient vs the block's median (DC excluded). Two
    photos of the same slide sit a few bits apart; different slides are
    ~32 bits apart.
    """
    import cv2
    import numpy as np

    gray = _cv2_gray(path)
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
    dct = cv2.dct(small.astype(np.float32))
    low = dct[:8, :8].copy()
    median = float(np.median(np.delete(low.ravel(), 0)))
    bits = low > median
    return int.from_bytes(np.packbits(bits.ravel()).tobytes(), "big")


def laplacian_sharpness(path: Path) -> float:
    """Laplacian variance — higher is sharper (focus/motion blur drops it)."""
    import cv2

    gray = _cv2_gray(path)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _photo_timestamp(path: Path) -> datetime:
    """EXIF ``DateTimeOriginal`` (assumed UTC — ordering within a talk is
    all it is used for) else the file mtime."""
    try:
        from PIL import Image

        with Image.open(path) as img:
            exif = img.getexif()
            raw = exif.get(36867)  # DateTimeOriginal in the EXIF IFD
            if raw is None:
                try:
                    raw = exif.get_ifd(0x8769).get(36867)
                except Exception:
                    log.debug(
                        "pres_photos: no EXIF IFD timestamp in %s", path, exc_info=True
                    )
                    raw = None
            if raw is None:
                raw = exif.get(306)  # DateTime in the base IFD
        if raw:
            return datetime.strptime(str(raw), "%Y:%m:%d %H:%M:%S").replace(tzinfo=UTC)
    except Exception:
        log.debug(
            "pres_photos: EXIF timestamp unreadable in %s; using mtime",
            path,
            exc_info=True,
        )
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def read_talk_photo(path: Path) -> TalkPhoto:
    """Read one frame: timestamp, pHash, sharpness. Raises ``ValueError``
    on undecodable input."""
    path = Path(path)
    return TalkPhoto(
        path=path,
        taken_at=_photo_timestamp(path),
        phash=phash_image(path),
        sharpness=laplacian_sharpness(path),
    )


def collect_talk_photos(
    source: Path | list[Path] | tuple[Path, ...],
) -> list[TalkPhoto]:
    """Scan a photo batch into ordered :class:`TalkPhoto` frames.

    ``source`` is a directory (image files only, non-recursive) or an
    explicit list of image paths. Undecodable files are skipped with a
    warning — one corrupt frame must not sink the talk. Frames order by
    ``(taken_at, name)``; ties and missing-EXIF batches still order
    deterministically by filename (``IMG_0042`` order survives).
    """
    if isinstance(source, Path):
        if not source.is_dir():
            raise ValueError(f"photo batch directory not found: {source}")
        paths = sorted(p for p in source.iterdir() if p.suffix.lower() in PHOTO_EXTS)
    else:
        paths = [Path(p) for p in source]
    photos: list[TalkPhoto] = []
    for p in paths:
        try:
            photos.append(read_talk_photo(p))
        except (OSError, ValueError) as exc:
            log.warning("pres_photos: skipping unreadable frame %s (%s)", p, exc)
    photos.sort(key=lambda ph: (ph.taken_at, ph.path.name))
    return photos


def hamming(a: int, b: int) -> int:
    """Bit distance between two 64-bit pHashes."""
    return (a ^ b).bit_count()


def dedupe_burst(
    photos: list[TalkPhoto], *, hamming_max: int = PHASH_HAMMING_MAX
) -> list[TalkPhoto]:
    """Collapse burst frames: within ``hamming_max`` bits of the previous
    *kept* frame the frame is the same slide re-shot — the sharper one
    (Laplacian variance) survives in the kept frame's position so slide
    order stays intact."""
    kept: list[TalkPhoto] = []
    for photo in photos:
        if kept and hamming(photo.phash, kept[-1].phash) <= hamming_max:
            if photo.sharpness > kept[-1].sharpness:
                kept[-1] = photo
            continue
        kept.append(photo)
    return kept


# ---------------------------------------------------------------------------
# Assemble — kept frames → one PDF
# ---------------------------------------------------------------------------


def _jpeg_bytes(path: Path, *, max_px: int | None = None) -> bytes:
    """EXIF-rotated RGB JPEG bytes for ``path`` (optionally thumbnailed)."""
    from PIL import Image, ImageOps

    with Image.open(path) as src:
        img = ImageOps.exif_transpose(src)
        if max_px is not None:
            img.thumbnail((max_px, max_px))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def assemble_talk_pdf(photos: list[TalkPhoto], out_path: Path) -> Path:
    """Write one PDF page per kept frame, image filling the page.

    Page boxes are scaled so the long side is at most
    :data:`_PDF_PAGE_MAX_PT` points; the embedded JPEG stays
    full-resolution so nothing the OCR could use is lost. The output is
    byte-deterministic for identical frames because the save omits MuPDF's
    random trailer ID.
    """
    import fitz
    from PIL import Image

    doc = fitz.open()
    try:
        for photo in photos:
            stream = _jpeg_bytes(photo.path)
            with Image.open(io.BytesIO(stream)) as probe:
                w, h = probe.size
            scale = min(1.0, _PDF_PAGE_MAX_PT / max(w, h))
            page = doc.new_page(width=w * scale, height=h * scale)
            page.insert_image(page.rect, stream=stream)
        doc.save(str(out_path), garbage=3, deflate=True, no_new_id=True)
    finally:
        doc.close()
    return out_path


def prepare_talk_pdf(
    source: Path | list[Path] | tuple[Path, ...],
    *,
    out_path: Path | None = None,
) -> TalkPdf:
    """Collect + dedupe + assemble one talk batch.

    The default filename includes the PDF SHA so a changed batch leaves
    earlier records pointing at their original bytes. Raises
    ``ValueError`` when no usable frames survive.
    """
    photos = collect_talk_photos(source)
    if not photos:
        raise ValueError(f"no usable photos in {source}")
    kept = dedupe_burst(photos)
    dropped = [p for p in photos if p not in kept]
    name = source.name if isinstance(source, Path) else "talk"
    if out_path is None:
        directory = (
            source.resolve()
            if isinstance(source, Path)
            else Path(tempfile.mkdtemp(prefix="precis-talk-"))
        )
        with tempfile.TemporaryDirectory(dir=directory, prefix=".talk-") as staging:
            staged = assemble_talk_pdf(kept, Path(staging) / "talk.pdf")
            sha = make_pdf_sha256(staged.read_bytes())
            out_path = directory / f"{sha}-photos.pdf"
            staged.chmod(0o600)
            staged.replace(out_path)
    else:
        assemble_talk_pdf(kept, out_path)
    return TalkPdf(
        pdf_path=out_path,
        kept=kept,
        dropped=dropped,
        name=name,
    )


# ---------------------------------------------------------------------------
# Extract — TalkPdf → PresToWrite
# ---------------------------------------------------------------------------


_OCR_MATH_RE = re.compile(r"\$\$.*?\$\$|(?<!\$)\$[^$\n]+\$(?!\$)", re.DOTALL)


def _slide_texts_via_marker(
    pdf_path: Path, slug: str, *, marker_timeout_s: float | None = None
) -> dict[int, str]:
    """Per-page OCR text for the assembled photo PDF via the existing
    Marker/Surya path (``kind='pres'`` → the chem-label gate retargets
    ``ChemicalBlock`` to ``Equation``). Page index keys — the physical
    page separators keep each slide on its own page. ``{}`` when the
    extractor produces nothing.

    Raises when Marker itself failed: ``extract_blocks_marker`` answers
    a wedge or timeout with its fitz fallback, which can never read an
    image-only photo page, so the fallback flag means no OCR happened —
    surfaced here so the ingest aborts for a retry instead of
    committing a textless deck."""
    from precis.ingest.marker import extract_blocks_marker

    fallback: dict[str, Any] = {}
    blocks = extract_blocks_marker(
        pdf_path,
        slug,
        kind="pres",
        timeout_s=marker_timeout_s,
        fallback_info=fallback,
    )
    if fallback.get("used_fallback"):
        raise RuntimeError(
            f"slide OCR unavailable for {pdf_path.name}: "
            f"{fallback.get('reason') or 'marker fell back to fitz'}"
        )
    by_page: dict[int, list[str]] = {}
    for b in blocks:
        text = str(b.get("text") or "").strip()
        if b.get("type") == "equation":
            text = "[Equation in slide photo]"
        else:
            text = _OCR_MATH_RE.sub("[Equation in slide photo]", text)
        page = b.get("page")
        if text and isinstance(page, int):
            by_page.setdefault(page, []).append(text)
    return {p: "\n\n".join(ts) for p, ts in by_page.items()}


def _slide_image(photo: TalkPhoto) -> tuple[str | None, str | None]:
    """``(base64, mime)`` thumbnail of the frame for the chunk's
    ``image_base64``, or ``(None, None)`` if it can't be encoded."""
    try:
        jpeg = _jpeg_bytes(photo.path, max_px=_SLIDE_IMAGE_MAX_PX)
        return base64.b64encode(jpeg).decode("ascii"), "image/jpeg"
    except Exception:
        log.warning(
            "pres_photos: cannot encode slide image %s", photo.path, exc_info=True
        )
        return None, None


def _uncleared_figure() -> dict[str, Any]:
    """Figure-clearance payload making the stored photo *un-cleared by
    default* under :func:`precis.utils.figure_clearance.figure_status`
    (``origin='third_party'`` with no granted permission)."""
    return {"origin": "third_party"}


def extract_talk_photos(
    talk: TalkPdf | Path | list[Path] | tuple[Path, ...],
    *,
    slug_hint: str | None = None,
    title_hint: str | None = None,
    ocr: bool = True,
    marker_timeout_s: float | None = None,
) -> PresToWrite:
    """Build a :class:`PresToWrite` from a photo batch.

    Accepts a :class:`TalkPdf` from :func:`prepare_talk_pdf` (the normal
    ingest path — the caller already needed the PDF's sha for its claim)
    or a raw directory/path list for one-shot extraction. With ``ocr``
    the assembled PDF goes through Marker/Surya for per-slide text;
    without it slides carry their photo and an empty body. A Marker
    failure propagates — the caller must not commit a textless deck, so
    the batch stays retryable.
    """
    if not isinstance(talk, TalkPdf):
        talk = prepare_talk_pdf(talk)
    pdf_path = talk.pdf_path
    pdf_bytes = pdf_path.read_bytes()
    pdf_sha256 = make_pdf_sha256(pdf_bytes)

    base = kebab_slug(talk.name) or "talk"
    earliest = min(p.taken_at for p in talk.kept)
    slug = slug_hint or f"{earliest.strftime('%Y-%m')}-{base}"
    title = title_hint or talk.name.replace("_", " ").replace("-", " ").strip()

    page_texts: dict[int, str] = {}
    if ocr:
        # A Marker failure propagates: committing a textless deck here
        # would also stamp the reference harvest complete over zero OCR
        # text, and the sha probe would then short-circuit every
        # resubmission — the batch could never retry OCR (gr690256
        # review). Per-slide OCR gaps still degrade to the photo below.
        page_texts = _slide_texts_via_marker(
            pdf_path, slug, marker_timeout_s=marker_timeout_s
        )

    slides: list[PresSlide] = []
    for pos, photo in enumerate(talk.kept):
        slide_title, body = _slide_from_page_text(page_texts.get(pos, ""), pos)
        b64, mime = _slide_image(photo)
        slides.append(
            PresSlide(
                pos=pos,
                text=body,
                slide_title=slide_title,
                page=pos,
                image_base64=b64,
                image_mime=mime,
                meta={
                    "source": SLIDE_OCR_SOURCE if ocr else "slide-photo",
                    "figure": _uncleared_figure(),
                    "photo_file": photo.path.name,
                    "captured_at": photo.taken_at.isoformat(),
                },
            )
        )

    return PresToWrite(
        slug=slug,
        title=title or pdf_path.name,
        pdf_sha256=pdf_sha256,
        pdf_page_count=len(talk.kept),
        pdf_size_bytes=len(pdf_bytes),
        pdf_storage_path=str(pdf_path),
        meta={
            "source_pdf": pdf_path.name,
            "source": PHOTO_BATCH_SOURCE,
            "photos_seen": len(talk.kept) + len(talk.dropped),
            "photos_kept": len(talk.kept),
            "burst_dropped": len(talk.dropped),
            "slide_ocr": bool(ocr and page_texts),
            "image_only_pages": sum(
                len("".join(s.text.split())) < MIN_PRES_TEXT_CHARS for s in slides
            ),
        },
        slides=slides,
    )


# ---------------------------------------------------------------------------
# Reference harvest — slide text → Crossref DOIs → meta + cites links
# ---------------------------------------------------------------------------

_YEAR_RE = re.compile(r"(?:19|20)\d\d")
#: Volume/page-shaped ``NN, MM`` (mirrors crossref_citation's feature).
_VOL_PAGE_RE = re.compile(r"\b\d{1,4}\s*[,:;]\s*[A-Za-z]?\d{1,7}\b")
_ET_AL_RE = re.compile(r"\bet\s+al\.?\b", re.IGNORECASE)
#: List-bullet furniture stripped before the citation-shape check. A
#: ``*`` counts as a bullet only when whitespace follows — otherwise
#: ``**Fig. 1**`` (Marker's caption emphasis) loses its opening ``**``
#: and the record stores a truncated line.
_BULLET_RE = re.compile(r"^(?:[\s\-•·\d.\)\]]|\*(?=\s))+")
#: A leading ``<names> et al.,`` author group. ``parse_citation`` folds
#: every pre-volume word into its ``journal`` feature, so leaving the
#: authors in caps ``_confidence`` at 3/4 forever and ``pick_unambiguous``
#: never fires on the most common slide format — strip the group for the
#: Crossref query (the raw line stays in the record).
_AUTHOR_GROUP_RE = re.compile(r"^(?P<author>.{1,80}?)\bet\s+al\.?,?\s+", re.IGNORECASE)
_LEADING_INITIALS_RE = re.compile(r"^(?:[^\W\d_]\.\s*)+")
#: A leading figure-caption label — ``Fig. 1:``, ``Figure 2a,`` — is the
#: same failure: ``fig`` becomes a required journal word no container
#: title can match, so the correct DOI is rejected. Stripped for the
#: query only; the record keeps the line as OCR'd.
_FIG_LABEL_RE = re.compile(
    r"^fig(?:ure)?s?\.?\s*\d+(?:\s*[-–]\s*\d+)?[a-z]?(?:\s*\([^)]*\))?"
    r"\s*[:;.,\-–—]?\s+",
    re.IGNORECASE,
)
#: Markdown emphasis Marker keeps around caption text — ``**Fig. 1**``,
#: ``*Figure 2:*``. Removed from the query before the label match so a
#: closing ``**`` can't shield the label from :data:`_FIG_LABEL_RE`.
_MD_EMPHASIS_RE = re.compile(r"[*_`]+")


def candidate_citations(text: str) -> list[str]:
    """Citation-shaped lines in one slide's OCR text.

    A candidate must carry a 4-digit year plus either ``et al`` or a
    volume/page ``NN, MM`` pair — the two shapes conference slides
    actually print ("Author et al., Journal vol, page (year)" and
    bare "Journal vol, page (year)"). Long/short lines are ignored.
    The returned line is the OCR'd one, list bullets aside: Marker's
    ``**Fig. 1**`` emphasis stays so the record stores the citation
    verbatim.
    """
    out: list[str] = []
    for raw in text.splitlines():
        line = _BULLET_RE.sub("", raw).strip()
        if not 15 <= len(line) <= 300:
            continue
        if not _YEAR_RE.search(line):
            continue
        if _ET_AL_RE.search(line) or _VOL_PAGE_RE.search(line):
            out.append(line)
    return out


def _crossref_query(cand: str) -> tuple[str, str]:
    """Return a journal-led Crossref query and the printed first surname.

    Marker keeps its markdown caption forms (``**Fig. 1** …``), so
    emphasis markers go first; then the slide furniture that
    ``parse_citation`` would fold into the ``journal`` feature — a
    leading figure-caption label, then a leading ``et al`` author
    group — is stripped. The raw line stays on the
    :class:`SlideReference` record.
    """
    query = _MD_EMPHASIS_RE.sub("", cand)
    query = _FIG_LABEL_RE.sub("", query, count=1)
    author_group = _AUTHOR_GROUP_RE.match(query)
    if author_group is None:
        return query or cand, ""
    author = author_group["author"].strip(" ,")
    surname = _LEADING_INITIALS_RE.sub("", author) or author
    return query[author_group.end() :], surname


def harvest_slide_references(
    slides: list[PresSlide],
    *,
    mailto: str = "",
    fetch: Fetch | None = None,
    raise_on_error: bool = False,
) -> list[SlideReference]:
    """Resolve candidate slide citations to DOIs via Crossref.

    Each unique candidate string goes through
    :func:`~precis.ingest.crossref_citation.resolve_citation`; only the
    single full-confidence hit (:func:`pick_unambiguous`) is kept — an
    ambiguous read is never silently written. The query separates the
    printed surname from the journal, so the surname can rule out a
    contradictory hit without affecting venue matching. Results dedupe on DOI.
    ``fetch`` is the transport seam for tests.
    """
    from precis.ingest._text_norm import surname_matches
    from precis.ingest.crossref_citation import pick_unambiguous, resolve_citation

    refs: list[SlideReference] = []
    seen_lines: set[str] = set()
    seen_dois: set[str] = set()
    for slide in slides:
        for cand in candidate_citations(slide.text):
            if cand in seen_lines:
                continue
            seen_lines.add(cand)
            query, surname = _crossref_query(cand)
            try:
                candidates = resolve_citation(
                    query, mailto, fetch=fetch, raise_on_error=raise_on_error
                )
            except Exception:
                if raise_on_error:
                    raise
                log.warning(
                    "pres_photos: citation resolve failed for %r",
                    cand,
                    exc_info=True,
                )
                continue
            hit = pick_unambiguous(
                [
                    candidate
                    for candidate in candidates
                    if not surname
                    or not candidate["first_author"]
                    or surname_matches(surname, candidate["first_author"])
                ]
            )
            if hit is None or hit["doi"] in seen_dois:
                continue
            seen_dois.add(hit["doi"])
            refs.append(
                SlideReference(
                    slide=slide.pos,
                    citation=cand,
                    doi=hit["doi"],
                    title=str(hit.get("title") or ""),
                )
            )
    return refs


def _pres_slide_from_chunk(chunk: ChunkRow) -> PresSlide:
    """Rebuild a :class:`PresSlide` from a stored ``pres_slide`` chunk.

    ``write_pres`` always stamps ``slide_title``/``page`` in the chunk
    meta, but slides appended or replaced through
    ``PresentationHandler.put`` can carry neither — the harvest only
    needs ``pos`` and ``text``, so fall back to the ord rather than
    failing before Crossref is reached.
    """
    meta = chunk.meta or {}
    page = meta.get("page")
    return PresSlide(
        pos=chunk.ord,
        text=chunk.text,
        slide_title=str(meta.get("slide_title") or f"Slide {chunk.ord + 1}"),
        page=page if isinstance(page, int) else chunk.ord,
    )


def retry_slide_references(store: Store, ref_id: int, *, mailto: str = "") -> None:
    """Resume the harvest from the persisted slide body under the batch claim."""
    ref = store.get_ref(kind="pres", id=ref_id)
    if ref is None:
        return
    meta = ref.meta or {}
    if meta.get("source") != PHOTO_BATCH_SOURCE or meta.get(
        "slide_references_complete"
    ):
        return
    slides = [
        _pres_slide_from_chunk(chunk)
        for chunk in store.chunks.list_chunks_for_ref_by_kind(ref_id, "pres_slide")
    ]
    record_slide_references(store, ref_id, slides, mailto=mailto)


def record_slide_references(
    store: Store,
    ref_id: int,
    slides: list[PresSlide],
    *,
    mailto: str = "",
    fetch: Fetch | None = None,
) -> list[SlideReference]:
    """Post-commit reference harvest for a photo-derived pres.

    Resolved DOIs land on ``refs.meta.references`` (with each hit's
    ``held_ref_id`` when the DOI is already in the corpus) and mint a
    ``cites`` link per held target — the slide deck cites the papers it
    photographs. A Crossref failure leaves the harvest unfinished so a
    submission of the same batch can retry from the stored OCR text.
    """
    from precis.ingest.db_writer import probe_existing

    try:
        resolved = harvest_slide_references(
            slides, mailto=mailto, fetch=fetch, raise_on_error=True
        )
    except Exception:
        log.warning(
            "pres_photos: reference harvest failed for ref_id=%s",
            ref_id,
            exc_info=True,
        )
        return []
    with store.pool.connection() as conn:
        entries: list[dict[str, Any]] = []
        held: list[tuple[SlideReference, int]] = []
        for ref in resolved:
            held_ref_id = probe_existing(doi=ref.doi, conn=conn)
            entries.append(
                {
                    "slide": ref.slide,
                    "citation": ref.citation,
                    "doi": ref.doi,
                    "title": ref.title,
                    "held_ref_id": held_ref_id,
                }
            )
            if held_ref_id is not None and held_ref_id != ref_id:
                held.append((ref, held_ref_id))
        store.stamp_ref_meta(
            ref_id,
            {"references": entries, "slide_references_complete": True},
            conn=conn,
        )
        for ref, held_ref_id in held:
            store.add_link(
                src_ref_id=ref_id,
                dst_ref_id=held_ref_id,
                relation="cites",
                set_by="system",
                meta={"source": "pres-photos", "slide": ref.slide},
                conn=conn,
            )
        conn.commit()
    if not resolved:
        return []
    store.append_event(
        ref_id,
        source="ingest:pres-photos",
        event="references",
        payload={
            "resolved": len(entries),
            "linked": len(held),
            "dois": [e["doi"] for e in entries],
        },
    )
    return resolved


__all__ = [
    "PHASH_HAMMING_MAX",
    "PHOTO_EXTS",
    "SLIDE_OCR_SOURCE",
    "SlideReference",
    "TalkPdf",
    "TalkPhoto",
    "assemble_talk_pdf",
    "candidate_citations",
    "collect_talk_photos",
    "dedupe_burst",
    "extract_talk_photos",
    "hamming",
    "harvest_slide_references",
    "laplacian_sharpness",
    "phash_image",
    "prepare_talk_pdf",
    "read_talk_photo",
    "record_slide_references",
    "retry_slide_references",
]

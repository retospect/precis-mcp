"""Deterministic paper-hygiene heals — the low-crud, self-healing sweeps.

These are the belt to the dedup braces: pure DB repairs with no judgment
and no network, safe to run unattended on a cadence (the ``paper_reconcile``
worker pass drives them). Each fixes a class of *legacy residue* left by
ingestion/edit bugs that the current code no longer produces:

* :func:`heal_drifted_cards` — a paper whose title was repaired but whose
  embedded ``card_combined`` search chunk was never rebuilt, so search
  still matches the old junk text. (All *current* write paths call
  ``rewrite_cards``; this heals history and makes the drift transient even
  if some future path forgets.)
* :func:`collapse_superseded_chains` — a retired ref whose
  ``meta.superseded_by`` points at *another* retired ref instead of the
  final live survivor (the "stub points at a stub" dereference chain).
* :func:`migrate_dangling_paper_links` — a non-``supersedes`` graph edge
  still pointing at a soft-deleted paper; repoint it to the survivor.
* :func:`requeue_stranded_fetches` — a stub that logged ``fetch_ok`` but
  never ingested (``pdf_sha256`` still NULL): the pre-2026-06-19 inbox
  misconfig black-holed the download, and the exponential fetch backoff
  then parked the stub ~30 days out. Clears the backoff **once** so the
  now-fixed pipeline re-fetches it.
* :func:`requeue_front_matter_only_papers` — a live paper whose only
  body is Elsevier's entitlement-limited preview page (title,
  affiliations, abstract, first paragraphs of the intro, printed
  footer — no references), fingerprinted by the footer boilerplate
  plus the absence of a reference list. Unlike the stranded-fetch class
  above, this ref DOES carry a ``pdf_sha256`` (the preview downloaded
  fine), so it's invisible to both ``requeue_stranded_fetches`` and the
  fetcher's own claim query until pinned. Clears the fetch backoff and
  stamps a one-shot ``meta.markup_refetch`` pin (gr372781 item 3) that
  :func:`precis.workers.fetch_oa.claim_stubs_to_fetch` admits despite
  the existing PDF and :func:`precis.ingest.db_writer.
  register_aliases_and_maybe_upgrade` uses to gate a body *replacement*
  once the re-fetch lands.
* :func:`requeue_placeholder_title_papers` — a live paper still carrying
  the ``PLACEHOLDER_TITLE`` sentinel a DOI-only acquire mints it with,
  even though ``paper_meta_enrich`` already visited it and kept the rest
  of the Crossref record. That pass never wrote ``refs.title``/``year``
  until it was taught to; clearing its ``meta.authors_resolved_at``
  idempotency stamp is the whole heal — the ref falls back into
  ``_claim_batch``'s predicate and the (now title-filling) pass re-runs
  over it. No network here: this only re-arms. Since the claim's
  recovery leg (gr658887) re-selects a stamped placeholder once per
  ``title_recovery_v`` version on its own, this is now the operator's
  *extra* re-arm — a forced re-visit for a dead end the version already
  spent.
* :func:`repair_front_matter_metadata` — a paper whose title the
  junk-title cascade repaired off chunk 0 but whose ``year``/``authors``
  kept ingest's guesses (ingestion year, blank or ``Nature User``
  byline): the cover page states both beside the title, and nothing
  read them (gr658886). Mines the byline/date back out of chunk 0 —
  year only on explicit publication-date evidence, byline only over
  placeholders — and stamps ``meta.front_matter_v`` so the pass stays
  cheap.
* :func:`heal_bodiless_pdfs` — a live paper that carries a ``pdf_sha256``
  but no body chunk (``ord >= 0``): the PDF leg promoted the stub and
  wrote no text, and nothing journalled why (gr453860). The one heal
  here that is not pure SQL: for a locally held, readable PDF it re-runs
  the body extraction (Marker, in a killable subprocess, the ref's own
  title/DOI as the article-spread target, gr463414) and writes the
  chunks; everything else it *judges* once — Elsevier entitlement
  preview, file missing on every node, corrupt or text-less PDF — and
  journals the verdict as a ``ref_events`` row (``source='heal:bodiless'``)
  so the next pass skips what it already judged. Still no network.
  :func:`heal_bodiless_ref` is the per-ref twin — same pipeline on one
  named ref, driven by the ``paper_reextract`` job (gr517423), with
  ``force`` to re-judge a sha the pass already settled.
* :func:`flag_spliced_issue_papers` — a live junk-titled paper whose body
  is a whole scanned journal issue spliced into one record (gr658690:
  pa453299, pa453293 — several unrelated articles concatenated, so no
  single title repair can resolve it). Detects the splice signature on
  stored chunks and journals it; :func:`raise_junk_title_papers` then
  routes the paper to a split todo instead of a title-fix todo.

All are dry-run by default and idempotent: a clean corpus yields empty
results and the next pass is a cheap no-op.

:func:`metadata_hygiene_stats` is a different animal — pure read-only
corpus-quality *counters* (no remediation, no dry-run flag), so a human
or ``/whatneedsdoing`` can see the author-format-drift backfill's
progress (and catch a future ingest path that bypasses the normalizer
again) without an ad-hoc prod sample. See its docstring for the
individual counters.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from precis.corpus_layout import resolve_local_pdf
from precis.identity import PLACEHOLDER_TITLE, is_placeholder_title
from precis.ingest.cards import rewrite_cards
from precis.ingest.db_writer import PaperToWrite, register_aliases_and_maybe_upgrade
from precis.ingest.paper_review import TITLE_REVIEW, title_row
from precis.ingest.pdf_identity import identity_verdict, read_leading_pages
from precis.ingest.pdf_sidecar import (
    export_name_query,
    is_garbage_title,
    is_pii,
)
from precis.store import Store
from precis.store._body_predicate import has_body_sql
from precis.store.revision_context import trust_door
from precis.store.types import Tag
from precis.utils.authors import author_display, author_names, is_junk_author_name

if TYPE_CHECKING:
    from collections.abc import Callable

    from precis.ingest.pipeline import BodyExtraction

log = logging.getLogger(__name__)

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _norm(s: str | None) -> str:
    """Lowercase + strip non-alphanumerics — punctuation/markup-insensitive."""
    return _NON_ALNUM.sub("", (s or "").lower())


# ---------------------------------------------------------------------------
# Card drift
# ---------------------------------------------------------------------------


def heal_drifted_cards(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[int]:
    """Rebuild ``card_combined`` chunks whose text lost the current title.

    A cheap SQL prefilter finds papers whose ``card_combined`` doesn't
    contain the title's first 25 chars; each candidate is then verified in
    Python against a punctuation-insensitive match (so an en-dash / markup
    difference is *not* treated as drift) before ``rewrite_cards`` rebuilds
    it from the live metadata. Returns the healed ``ref_id``s.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id "
            "FROM refs r "
            "JOIN chunks c ON c.ref_id = r.ref_id "
            "               AND c.chunk_kind = 'card_combined' "
            "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
            "  AND r.title IS NOT NULL AND btrim(r.title) <> '' "
            "  AND position(lower(left(r.title, 25)) in lower(c.text)) = 0 "
            "ORDER BY r.ref_id"
        ).fetchall()
    candidates = [int(r[0]) for r in rows]
    if limit:
        candidates = candidates[:limit]

    healed: list[int] = []
    for rid in candidates:
        ref = store.fetch_refs_by_ids([rid]).get(rid)
        if ref is None or not ref.title:
            continue
        title = ref.title
        # Shape-tolerant: ``ref.authors`` may hold ``{"name"}`` or the
        # canonical ``{"given", "family"}`` shape — a bare ``.get("name")``
        # filter would silently drop the latter from the rebuilt card.
        authors_display = author_names(ref.authors)
        meta = ref.meta or {}
        abstract = meta.get("abstract", "")
        abstract = abstract if isinstance(abstract, str) else ""
        kw_raw = meta.get("keywords", [])
        keywords = list(kw_raw) if isinstance(kw_raw, list) else []

        with store.pool.connection() as conn:
            got = conn.execute(
                "SELECT text FROM chunks "
                "WHERE ref_id = %s AND chunk_kind = 'card_combined' LIMIT 1",
                (rid,),
            ).fetchone()
        if got is None:
            continue
        tnorm = _norm(title)[:60]
        # Genuine drift only: the current title isn't in the card even after
        # normalising punctuation/markup away — so the card carries a
        # different (stale) title, not just a formatting variant.
        if tnorm and tnorm in _norm(got[0]):
            continue
        if dry_run:
            healed.append(rid)
            continue
        with store.tx() as conn:
            rewrite_cards(
                conn,
                rid,
                title=title,
                author_names=authors_display,
                abstract=abstract,
                keywords=keywords,
            )
        healed.append(rid)
    if healed and not dry_run:
        log.info("paper_hygiene: rebuilt %d drifted card(s)", len(healed))
    return healed


# ---------------------------------------------------------------------------
# Superseded-chain collapse
# ---------------------------------------------------------------------------


def _terminal_survivor(conn: Any, start_ref_id: int) -> int | None:
    """Follow ``meta.superseded_by`` to the ref that has none (the final
    survivor). Returns None on a cycle or a broken pointer."""
    seen: set[int] = set()
    cur = start_ref_id
    while True:
        if cur in seen:
            return None  # cycle guard
        seen.add(cur)
        row = conn.execute(
            "SELECT meta->>'superseded_by' FROM refs WHERE ref_id = %s", (cur,)
        ).fetchone()
        if row is None:
            return None
        if row[0] is None:
            return cur
        cur = int(row[0])


def collapse_superseded_chains(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[tuple[int, int]]:
    """Repoint ``meta.superseded_by`` chains at the final live survivor.

    Finds retired refs whose ``superseded_by`` target is *itself* retired
    (superseded) and rewrites the pointer to the terminal survivor, so a
    dereference is always one hop. Returns ``(ref_id, terminal)`` pairs.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, (r.meta->>'superseded_by')::bigint "
            "FROM refs r "
            "JOIN refs s ON s.ref_id = (r.meta->>'superseded_by')::bigint "
            "WHERE r.kind = 'paper' AND r.meta ? 'superseded_by' "
            "  AND s.meta ? 'superseded_by' "
            "ORDER BY r.ref_id"
        ).fetchall()
    pairs = [(int(a), int(b)) for a, b in rows]
    if limit:
        pairs = pairs[:limit]

    fixed: list[tuple[int, int]] = []
    for rid, mid in pairs:
        with store.pool.connection() as conn:
            terminal = _terminal_survivor(conn, mid)
        if terminal is None or terminal in (mid, rid):
            continue
        if not dry_run:
            with store.tx() as conn:
                store.stamp_ref_meta(rid, {"superseded_by": terminal}, conn=conn)
        fixed.append((rid, terminal))
    if fixed and not dry_run:
        log.info("paper_hygiene: collapsed %d superseded chain(s)", len(fixed))
    return fixed


# ---------------------------------------------------------------------------
# Dangling links to soft-deleted papers
# ---------------------------------------------------------------------------


@trust_door("computed")
def migrate_dangling_paper_links(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[int]:
    """Repoint non-``supersedes`` edges off soft-deleted papers.

    A ``supersedes`` edge legitimately points at the retired ref (it's the
    audit record); every *other* relation pointing at a soft-deleted paper
    is a dangling dereference and is moved to the survivor
    (``meta.superseded_by``), dropping the row instead when the move would
    self-loop or collide with an existing survivor edge. Returns the
    ``link_id``s acted on.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.link_id, l.src_ref_id, l.relation, "
            "       (tgt.meta->>'superseded_by')::bigint AS surv "
            "FROM links l "
            "JOIN refs tgt ON tgt.ref_id = l.dst_ref_id "
            "WHERE tgt.kind = 'paper' AND tgt.retired_at IS NOT NULL "
            "  AND l.relation <> 'supersedes' AND tgt.meta ? 'superseded_by' "
            "ORDER BY l.link_id"
        ).fetchall()
    dangling = [(int(r[0]), r[1], r[2], int(r[3])) for r in rows]
    if limit:
        dangling = dangling[:limit]

    acted: list[int] = []
    for link_id, src, relation, surv in dangling:
        if not dry_run:
            with store.tx() as conn:
                # A self-loop (src already the survivor) or an existing
                # equivalent survivor edge → drop; otherwise repoint.
                collides = (
                    src == surv
                    or conn.execute(
                        "SELECT 1 FROM links "
                        "WHERE src_ref_id IS NOT DISTINCT FROM %s AND dst_ref_id = %s "
                        "  AND relation = %s AND link_id <> %s LIMIT 1",
                        (src, surv, relation, link_id),
                    ).fetchone()
                    is not None
                )
                if collides:
                    conn.execute("DELETE FROM links WHERE link_id = %s", (link_id,))
                else:
                    conn.execute(
                        "UPDATE links SET dst_ref_id = %s WHERE link_id = %s",
                        (surv, link_id),
                    )
        acted.append(link_id)
    if acted and not dry_run:
        log.info("paper_hygiene: migrated %d dangling link(s)", len(acted))
    return acted


# ---------------------------------------------------------------------------
# Stranded OA fetches
# ---------------------------------------------------------------------------

#: Minimum age a ``fetch_ok`` must reach before a still-stub paper counts
#: as *stranded* (env ``PRECIS_OA_STRANDED_HOURS``). Comfortably past the
#: watcher's ingest latency (minutes) so a just-downloaded PDF mid-ingest
#: is never swept, yet far under the fetcher's ~30-day backoff cap so the
#: stub is rescued long before it would retry on its own.
_STRANDED_HOURS_DEFAULT = 48


def _stranded_hours() -> int:
    try:
        return max(1, int(os.environ.get("PRECIS_OA_STRANDED_HOURS", "").strip()))
    except (TypeError, ValueError):
        return _STRANDED_HOURS_DEFAULT


def requeue_stranded_fetches(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[int]:
    """Re-queue stubs that logged ``fetch_ok`` but never ingested.

    The signature — ``kind='paper'``, ``pdf_sha256 IS NULL``, and a
    ``fetcher:%`` ``fetch_ok`` event older than
    ``PRECIS_OA_STRANDED_HOURS`` (default 48h) — is the fingerprint of
    the pre-2026-06-19 inbox misconfig (stuck stub #34736): the bytes
    downloaded (``fetch_ok``) but landed in a directory no watcher
    scanned, so nothing ingested, and the exponential fetch backoff then
    parked the stub ~30 days out — it will not self-recover promptly.

    The heal clears the backoff **once**: it deletes the stub's
    ``fetcher:%`` events (so :func:`claim_stubs_to_fetch` sees zero
    attempts and re-qualifies it on the next fetch pass, feeding it back
    through the now-fixed pipeline) and stamps ``meta.oa_requeued`` as a
    one-shot guard. A stub that fails *again* after re-queue re-enters
    normal backoff but — carrying the marker — is never re-queued a
    second time, so this cannot spin. An ``oa_requeued`` breadcrumb
    (source ``paper_reconcile``, deliberately **not** ``fetcher:%`` so it
    doesn't re-arm the backoff) preserves the audit trail the delete
    removes.

    Returns the ref_ids re-queued.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, fe.attempts, fe.last_ok
              FROM refs r
              JOIN LATERAL (
                    SELECT count(*) AS attempts,
                           max(e.ts) FILTER (WHERE e.event = 'fetch_ok') AS last_ok
                      FROM ref_events e
                     WHERE e.ref_id = r.ref_id AND e.source LIKE 'fetcher:%%'
              ) fe ON TRUE
             WHERE r.kind = 'paper'
               AND r.pdf_sha256 IS NULL
               AND r.retired_at IS NULL
               AND NOT (r.meta ? 'oa_requeued')
               AND fe.last_ok IS NOT NULL
               AND fe.last_ok < now() - make_interval(hours => %s)
             ORDER BY r.ref_id
            """,
            (_stranded_hours(),),
        ).fetchall()
    stranded = [(int(r[0]), int(r[1]), r[2]) for r in rows]
    if limit:
        stranded = stranded[:limit]

    requeued: list[int] = []
    for ref_id, attempts, last_ok in stranded:
        if not dry_run:
            last_ok_iso = last_ok.isoformat() if last_ok is not None else None
            with store.tx() as conn:
                conn.execute(
                    "DELETE FROM ref_events "
                    "WHERE ref_id = %s AND source LIKE 'fetcher:%%'",
                    (ref_id,),
                )
                conn.execute(
                    "UPDATE refs SET meta = meta || %s WHERE ref_id = %s",
                    (
                        Jsonb(
                            {
                                "oa_requeued": {
                                    "at": datetime.now(UTC).isoformat(),
                                    "prior_attempts": attempts,
                                    "last_ok": last_ok_iso,
                                }
                            }
                        ),
                        ref_id,
                    ),
                )
                store.append_event(
                    ref_id,
                    source="paper_reconcile",
                    event="oa_requeued",
                    payload={"prior_attempts": attempts, "last_ok": last_ok_iso},
                    conn=conn,
                )
        requeued.append(ref_id)
    if requeued and not dry_run:
        log.info("paper_hygiene: re-queued %d stranded OA fetch(es)", len(requeued))
    return requeued


# ---------------------------------------------------------------------------
# Front-matter-only Elsevier previews
# ---------------------------------------------------------------------------

#: Cap on body-chunk count for a candidate front-matter-only preview.
#: Elsevier's entitlement-limited preview PDF — title, affiliations,
#: keywords, abstract, the first paragraphs of the intro, and the
#: printed page footer — ingests as ~8 body chunks; a real full-text
#: paper runs into the dozens-to-hundreds. 12 sits comfortably above
#: the observed preview shape and comfortably below any genuine paper.
_FRONT_MATTER_MAX_CHUNKS = 12

#: Elsevier's printed-page-footer boilerplate — present on the preview
#: PDF's one page (it's running-header/footer furniture, not article
#: content) and never its own chunk in a genuine full-text ingest. Any
#: one hit fingerprints the entitlement-limited preview.
_ELSEVIER_FOOTER_SIGNATURES = (
    "%Contents lists available at ScienceDirect%",
    "%journal homepage: www.elsevier.com%",
    "%including those for text and data mining%",
)

#: A real full-text paper has a reference list; its absence alongside
#: an Elsevier footer chunk is the front-matter-only fingerprint — the
#: preview stops after the intro, long before References /
#: Acknowledgements.
_BACK_MATTER_SIGNATURES = (
    "%References%",
    "%Bibliography%",
    "%Acknowledg%",
)


def requeue_front_matter_only_papers(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[int]:
    """Re-queue live papers whose only body is an Elsevier entitlement preview.

    Elsevier's Article Retrieval API can return a well-formed,
    complete ``%PDF-`` response that is nonetheless only the
    entitlement-limited preview page — title, affiliations, keywords,
    abstract, the first paragraphs of the intro, and the printed-page
    footer — with no error and nothing to distinguish it from a
    genuine full-text fetch. It ingests silently as a handful (~8) of
    front-matter chunks, carrying a real ``pdf_sha256`` — invisible to
    :func:`requeue_stranded_fetches` (which keys on a NULL hash) and to
    the fetcher's own claim query (same reason). ~7800 prod papers are
    affected (gr372781 item 3); the markup-first XML leg
    (``PRECIS_FETCH_MARKUP`` / ``fetch_oa._try_elsevier_markup``) fixes
    this going forward but does nothing for what's already ingested.

    The signature: a live paper that (a) has a ``fetcher:elsevier``
    ``fetch_ok`` but no ``fetcher:elsevier_xml`` one — the markup leg
    can't be fooled by this failure mode (a non-entitled DOI answers
    its XML request with an error body, not a truncated-but-valid
    one), so its presence would mean the markup body already landed;
    (b) between 1 and :data:`_FRONT_MATTER_MAX_CHUNKS` body chunks;
    (c) one of which matches the Elsevier printed-footer boilerplate
    (:data:`_ELSEVIER_FOOTER_SIGNATURES`); and (d) none of which look
    like a reference list (:data:`_BACK_MATTER_SIGNATURES`) — the
    footer without a References section is what a genuine short paper
    never looks like.

    The heal deletes the ref's ``fetcher:%`` events (clears the
    backoff, same mechanism and reasoning as
    :func:`requeue_stranded_fetches`) and stamps a one-shot
    ``meta.markup_refetch`` pin that two other pieces of this backfill
    key on: :func:`precis.workers.fetch_oa.claim_stubs_to_fetch` admits
    the ref back into the fetch claim *despite* its existing PDF, and
    :func:`precis.ingest.db_writer.register_aliases_and_maybe_upgrade`
    uses the pin to gate a body **replacement** (never an in-place
    update — see that function) once the re-fetch lands. A
    ``paper_reconcile``/``markup_refetch_queued`` breadcrumb (source
    deliberately not ``fetcher:%``, so it doesn't re-arm the backoff it
    just cleared) preserves the audit trail the delete removes.

    Returns the ref_ids selected (dry-run returns what it *would* act
    on, without writing).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, cnt.body_chunks
              FROM refs r
              JOIN LATERAL (
                    SELECT count(*) AS body_chunks
                      FROM chunks c
                     WHERE c.ref_id = r.ref_id AND c.ord >= 0
              ) cnt ON TRUE
             WHERE r.kind = 'paper'
               AND r.retired_at IS NULL
               AND r.pdf_sha256 IS NOT NULL
               AND NOT (r.meta ? 'markup_refetch')
               AND cnt.body_chunks BETWEEN 1 AND %s
               AND EXISTS (
                     SELECT 1 FROM ref_events e
                      WHERE e.ref_id = r.ref_id
                        AND e.source = 'fetcher:elsevier' AND e.event = 'fetch_ok'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM ref_events e
                      WHERE e.ref_id = r.ref_id
                        AND e.source = 'fetcher:elsevier_xml' AND e.event = 'fetch_ok'
                   )
               AND EXISTS (
                     SELECT 1 FROM chunks c
                      WHERE c.ref_id = r.ref_id AND c.ord >= 0
                        AND c.text ILIKE ANY(%s)
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM chunks c
                      WHERE c.ref_id = r.ref_id AND c.ord >= 0
                        AND c.text ILIKE ANY(%s)
                   )
             ORDER BY r.ref_id
            """,
            (
                _FRONT_MATTER_MAX_CHUNKS,
                list(_ELSEVIER_FOOTER_SIGNATURES),
                list(_BACK_MATTER_SIGNATURES),
            ),
        ).fetchall()
    candidates = [(int(r[0]), int(r[1])) for r in rows]
    if limit:
        candidates = candidates[:limit]

    queued: list[int] = []
    for ref_id, body_chunks in candidates:
        if not dry_run:
            with store.tx() as conn:
                conn.execute(
                    "DELETE FROM ref_events "
                    "WHERE ref_id = %s AND source LIKE 'fetcher:%%'",
                    (ref_id,),
                )
                conn.execute(
                    "UPDATE refs SET meta = meta || %s WHERE ref_id = %s",
                    (
                        Jsonb(
                            {
                                "markup_refetch": {
                                    "at": datetime.now(UTC).isoformat(),
                                    "reason": "front-matter-only body",
                                    "body_chunks": body_chunks,
                                }
                            }
                        ),
                        ref_id,
                    ),
                )
                store.append_event(
                    ref_id,
                    source="paper_reconcile",
                    event="markup_refetch_queued",
                    payload={"body_chunks": body_chunks},
                    conn=conn,
                )
        queued.append(ref_id)
    if queued and not dry_run:
        log.info(
            "paper_hygiene: re-queued %d front-matter-only Elsevier paper(s)",
            len(queued),
        )
    return queued


# ---------------------------------------------------------------------------
# Bodiless PDFs — held bytes, no extracted text
# ---------------------------------------------------------------------------

#: ``ref_events.source`` every bodiless-heal verdict is journalled under.
#: One row per (ref, pdf_sha256) judged; the candidate query excludes a ref
#: whose *current* sha already has a verdict, so a re-fetch that lands a
#: different file is judged afresh while a settled verdict is never
#: revisited. Deliberately not ``fetcher:%`` (it must not touch the fetch
#: backoff) and not ``paper_reconcile`` (the other heals' breadcrumb
#: source) so ``view='log'`` and the stats split read it unambiguously.
BODILESS_HEAL_SOURCE = "heal:bodiless"

#: Open tag on a ref whose text could not be extracted even after a retry
#: (scanned / image-only, or the extractor returns nothing). Marker already
#: OCRs internally and there is no separate OCR engine, so this is the
#: terminal "needs an OCR/repair pass by an operator" flag; the heal never
#: retries a flagged (ref, sha).
NEEDS_OCR_TAG = "body:needs_ocr"

#: Fetch legs whose ``fetch_ok`` means "Elsevier's Article Retrieval API
#: answered" — for a non-entitled DOI that is a well-formed one-page
#: preview, and re-running Marker over it would turn a bodiless paper into
#: a preview-body one (worse: it then looks done). A bodiless ref whose
#: newest ``fetch_ok`` came from one of these gets the ``preview`` verdict
#: and is never re-extracted; the entitlement fix (td462729) re-fetches
#: through the markup leg, which lands a body the normal way.
_PREVIEW_FETCH_SOURCES: frozenset[str] = frozenset(
    {"fetcher:elsevier", "fetcher:elsevier_xml"}
)

#: Default Marker wall-clock budget per PDF in the heal — the same 900 s the
#: watcher uses (``precis ingest --watch --marker-timeout-s``). Non-zero so
#: Marker always runs in a killable child here: the heal runs inside the
#: ``paper_reconcile`` pass, which must not wedge on one bad file.
BODILESS_MARKER_TIMEOUT_S = 900.0

_EXTRACT_PER_PASS_DEFAULT = 5


def bodiless_extract_per_pass() -> int:
    """How many Marker runs one unattended ``paper_reconcile`` pass may spend
    on bodiless PDFs (env ``PRECIS_BODILESS_HEAL_EXTRACT_PER_PASS``, default
    5; ``0`` = judge only, never extract). The cheap verdicts (preview,
    missing, unreadable) are not capped — only the heavy leg is, so a
    24-hourly pass drains the readable tail a few papers at a time without
    pinning a node's memory for an hour; ``precis bodiless-heal --apply``
    is the operator's way to do the bulk in one go."""
    try:
        return max(0, int(os.environ["PRECIS_BODILESS_HEAL_EXTRACT_PER_PASS"].strip()))
    except (KeyError, ValueError):
        return _EXTRACT_PER_PASS_DEFAULT


@dataclass(frozen=True)
class BodilessOutcome:
    """One bodiless paper's verdict from :func:`heal_bodiless_pdfs`.

    ``outcome`` is one of:

    * ``extracted`` — body chunks written from the stored PDF (journalled).
    * ``preview`` — Elsevier entitlement preview; not re-extracted (journalled).
    * ``missing_file`` — no node holds the bytes (journalled).
    * ``unreadable`` — the PDF does not open, has no pages, has no text
      layer, or the extractor returned no body; ``reason`` says which
      (journalled).
    * ``extract_retry`` — the extractor returned no body chunks the first
      time; journalled once so the next pass re-runs it (a transient Marker
      failure is possible). The second empty result is ``unreadable`` +
      :data:`NEEDS_OCR_TAG`; never a third attempt.
    * ``readable`` — dry-run only: would be extracted.
    * ``identity_mismatch`` — the file's leading pages do not match the
      ref's title/DOI (``pdf_identity``); the wrong file is attached —
      journalled keyed on the *judged* title so the pass skips it while
      the title stands but re-tries once the title is repaired
      (gr517423). Junk titles (placeholder / garbage / filename-like)
      never reach the gate — they carry no identity signal.
    * ``deferred`` — readable, but this pass's extraction cap is spent or
      the file lives on another node; retried next pass (not journalled).
    """

    ref_id: int
    pdf_sha256: str
    outcome: str
    reason: str = ""
    chunks_written: int = 0
    path: str | None = None
    #: Terminal text-less verdict: Marker (which OCRs internally) has had its
    #: retry and found nothing, so the ref is tagged :data:`NEEDS_OCR_TAG`.
    needs_ocr: bool = False

    def line(self) -> str:
        bits = [f"ref_id={self.ref_id}", self.outcome]
        if self.chunks_written:
            bits.append(f"chunks={self.chunks_written}")
        if self.reason:
            bits.append(f"({self.reason})")
        return "  ".join(bits)


@dataclass(frozen=True)
class _BodilessCandidate:
    ref_id: int
    pdf_sha256: str
    title: str | None
    storage_path: str
    cite_keys: tuple[str, ...]
    last_fetch_source: str | None
    paper_id: str
    doi: str | None = None
    empty_retries: int = 0


def _bodiless_candidates(
    store: Store,
    *,
    limit: int | None,
    ref_id: int | None = None,
    force: bool = False,
) -> list[_BodilessCandidate]:
    """Live papers with a ``pdf_sha256`` and no body chunk whose current
    sha has no ``heal:bodiless`` verdict yet, oldest ref first.

    ``ref_id`` restricts the scan to one ref (the ``paper_reextract``
    job's per-ref path); ``force`` drops the per-sha verdict-event
    exclusion, so a sha already judged once is re-judged on demand —
    the recorded exclusion is what keeps the unattended pass
    idempotent, an explicit re-extract overrides it."""
    verdict_gate = (
        ""
        if force
        else """AND NOT EXISTS (
                 SELECT 1 FROM ref_events j
                  WHERE j.ref_id = r.ref_id AND j.source = %s
                    AND j.event <> 'extract_retry'
                    AND j.payload->>'pdf_sha256' = r.pdf_sha256::text
                    AND (j.event <> 'identity_mismatch'
                         OR j.payload->>'title'
                            IS NOT DISTINCT FROM r.title)
               )"""
    )
    ref_gate = "AND r.ref_id = %s" if ref_id is not None else ""
    sql = f"""
        SELECT r.ref_id, r.pdf_sha256, r.title,
               coalesce(p.storage_path, '') AS storage_path,
               array_remove(array_agg(DISTINCT ri.id_value), NULL) AS cite_keys,
               lf.source AS last_fetch_source,
               (SELECT pid.id_value FROM ref_identifiers pid
                 WHERE pid.ref_id = r.ref_id AND pid.id_kind = 'paper_id'
                 LIMIT 1) AS paper_id,
               (SELECT min(rdi.id_value) FROM ref_identifiers rdi
                 WHERE rdi.ref_id = r.ref_id AND rdi.id_kind = 'doi') AS doi,
               (SELECT count(*) FROM ref_events x
                 WHERE x.ref_id = r.ref_id AND x.source = %s
                   AND x.event = 'extract_retry'
                   AND x.payload->>'pdf_sha256' = r.pdf_sha256::text
               ) AS empty_retries
          FROM refs r
          LEFT JOIN pdfs p ON p.pdf_sha256 = r.pdf_sha256
          LEFT JOIN ref_identifiers ri
                 ON ri.ref_id = r.ref_id AND ri.id_kind = 'cite_key'
          LEFT JOIN LATERAL (
                SELECT e.source FROM ref_events e
                 WHERE e.ref_id = r.ref_id AND e.event = 'fetch_ok'
                   AND starts_with(e.source, 'fetcher:')
                 ORDER BY e.ts DESC LIMIT 1
          ) lf ON TRUE
         WHERE r.kind = 'paper'
           AND r.retired_at IS NULL
           AND r.pdf_sha256 IS NOT NULL
           AND NOT {has_body_sql("r")}
           {verdict_gate}
           {ref_gate}
         GROUP BY r.ref_id, r.pdf_sha256, r.title, p.storage_path, lf.source
         ORDER BY r.ref_id
    """
    params: list[Any] = [BODILESS_HEAL_SOURCE]
    if not force:
        params.append(BODILESS_HEAL_SOURCE)
    if ref_id is not None:
        params.append(ref_id)
    with store.pool.connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    out: list[_BodilessCandidate] = []
    for (
        ref_id,
        sha,
        title,
        storage_path,
        cite_keys,
        last_src,
        paper_id,
        doi,
        retries,
    ) in rows:
        # The slug is one of the ``cite_key`` identifiers (v2: ``refs.slug``
        # is gone), so the aggregate already carries it.
        keys = sorted(k for k in (cite_keys or ()) if k)
        out.append(
            _BodilessCandidate(
                ref_id=int(ref_id),
                pdf_sha256=str(sha).strip(),
                title=title,
                storage_path=str(storage_path or ""),
                cite_keys=tuple(keys),
                last_fetch_source=last_src,
                paper_id=str(paper_id) if paper_id else f"ref{int(ref_id)}",
                doi=str(doi) if doi else None,
                empty_retries=int(retries or 0),
            )
        )
    if limit:
        out = out[:limit]
    return out


def _probe_pdf(path: Path) -> tuple[int, int]:
    """``(page_count, pages_with_text)`` for the PDF at ``path`` — a cheap
    PyMuPDF pass. Raises whatever fitz raises on a file that does not open
    (the caller records that as ``unreadable``)."""
    import fitz

    with fitz.open(str(path)) as doc:
        pages = int(doc.page_count)
        with_text = sum(1 for page in doc if page.get_text("text").strip())
    return pages, with_text


def _default_body_extractor(
    marker_timeout_s: float | None,
) -> Callable[[Path, _BodilessCandidate], BodyExtraction]:
    from precis.ingest.pipeline import extract_body

    def _run(path: Path, cand: _BodilessCandidate) -> BodyExtraction:
        # The ref's own identity is the article-spread target (gr463414),
        # so a healed multi-article PDF is trimmed like a fresh ingest.
        title = "" if is_placeholder_title(cand.title) else (cand.title or "")
        return extract_body(
            path,
            cand.paper_id,
            marker_timeout_s=marker_timeout_s,
            target_title=title,
            target_doi=cand.doi,
        )

    return _run


def _journal_bodiless(
    store: Store, cand: _BodilessCandidate, outcome: BodilessOutcome, *, conn: Any
) -> None:
    payload: dict[str, Any] = {"pdf_sha256": cand.pdf_sha256}
    if outcome.reason:
        payload["reason"] = outcome.reason
    if outcome.path:
        payload["path"] = outcome.path
    if outcome.outcome == "identity_mismatch":
        # Keyed on the judged title: ``_bodiless_candidates`` excludes a
        # mismatch only while the ref's title still reads the same, so a
        # repaired title (``repair_junk_title_papers`` runs after the
        # heal in the same pass) re-arms the sha for a later pass.
        payload["title"] = cand.title
    if outcome.outcome == "extracted":
        payload["chunks"] = outcome.chunks_written
    if outcome.needs_ocr:
        payload["route"] = "ocr"
    store.append_event(
        cand.ref_id,
        source=BODILESS_HEAL_SOURCE,
        event=outcome.outcome,
        payload=payload,
        conn=conn,
    )


def _journal_spread(
    store: Store, ref_id: int, spread: dict[str, Any], path: Path, *, conn: Any
) -> None:
    """Journal a multi-article spread found by the heal's re-extraction
    (gr463414) — the same ``ingest:spread`` shape and ``multi-article`` tag
    :func:`precis.ingest.add._note_article_spread` writes on the ingest path,
    so the one monitoring query covers both."""
    from precis.ingest.add import ARTICLE_SPREAD_SOURCE, MULTI_ARTICLE_TAG

    store.append_event(
        ref_id,
        source=ARTICLE_SPREAD_SOURCE,
        event=str(spread.get("verdict") or ""),
        payload={**spread, "file": path.name},
        conn=conn,
    )
    if spread.get("verdict") == "ambiguous" or spread.get("residual"):
        store.add_tag(ref_id, Tag.open(MULTI_ARTICLE_TAG), set_by="system", conn=conn)


def _identity_title(title: str | None) -> str:
    """The title the ``pdf_identity`` gate may judge against — ``""``
    (identity ``unchecked``, the file proceeds) when the stored title is
    junk: a placeholder, a garbage embedded ``dc:title``, or a
    filename-like export stamp. Junk text carries no identity signal, so
    a mismatch verdict on it would wrongly strand a healeable ref
    (gr517423 r3 — the same rule the title-repair pass applies)."""
    t = (title or "").strip()
    if not t or is_placeholder_title(t) or is_garbage_title(t):
        return ""
    if is_filename_like_title(t):
        return ""
    return t


def _heal_one_candidate(
    store: Store,
    cand: _BodilessCandidate,
    *,
    corpus_dirs: tuple[Path, ...],
    dry_run: bool,
    extract: Callable[[Path, _BodilessCandidate], BodyExtraction],
    spend_extract: Callable[[], bool],
) -> BodilessOutcome:
    """Judge — and where possible heal — one bodiless candidate.

    The per-ref body of the :func:`heal_bodiless_pdfs` loop, shared with
    :func:`heal_bodiless_ref` (the ``paper_reextract`` job's path): same
    probe order (preview → file presence → readability → extract), same
    verdict journalling. ``spend_extract()`` is called once a readable
    file is about to be extracted — ``False`` means the pass's
    extraction cap is spent and the verdict is ``deferred`` instead.
    """
    rid, sha = cand.ref_id, cand.pdf_sha256

    def _settle(out: BodilessOutcome) -> BodilessOutcome:
        if dry_run or out.outcome in ("readable", "deferred"):
            return out
        with store.tx() as conn:
            _journal_bodiless(store, cand, out, conn=conn)
            if out.needs_ocr:
                store.add_tag(
                    cand.ref_id, Tag.open(NEEDS_OCR_TAG), set_by="system", conn=conn
                )
        return out

    if cand.last_fetch_source in _PREVIEW_FETCH_SOURCES:
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "preview",
                reason=f"Elsevier entitlement preview ({cand.last_fetch_source})",
            )
        )

    path = resolve_local_pdf(corpus_dirs, cand.storage_path, cand.cite_keys)
    if path is None:
        if store.pdf_held_anywhere(sha):
            return _settle(
                BodilessOutcome(rid, sha, "deferred", reason="held on another node")
            )
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "missing_file",
                reason=f"not on disk (storage_path={cand.storage_path or '-'})",
            )
        )

    try:
        pages, with_text = _probe_pdf(path)
    except Exception as exc:
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "unreadable",
                reason=f"corrupt: {str(exc)[:160]}",
                path=str(path),
            )
        )
    if pages == 0:
        return _settle(
            BodilessOutcome(
                rid, sha, "unreadable", reason="empty: 0 pages", path=str(path)
            )
        )
    if with_text == 0:
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "unreadable",
                reason=f"scanned: {pages} page(s), no text layer",
                path=str(path),
                needs_ocr=True,
            )
        )

    # Identity gate (gr517423): the stored file must look like the paper
    # the ref describes before its text becomes the body — a merge can
    # leave another paper's pdf attached. ``unchecked`` proceeds: a ref
    # with no usable title or doi can only be judged by the file.
    _, texts = read_leading_pages(path)
    identity, detail = identity_verdict(
        texts,
        title=_identity_title(cand.title),
        doi=cand.doi,
    )
    if identity == "mismatch":
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "identity_mismatch",
                reason=f"pdf text is not this paper: {detail or '-'}",
                path=str(path),
            )
        )

    if dry_run:
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "readable",
                reason=f"{with_text}/{pages} text pages",
                path=str(path),
            )
        )
    if not spend_extract():
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "deferred",
                reason="extraction cap reached",
                path=str(path),
            )
        )

    try:
        body = extract(path, cand)
    except Exception as exc:
        # extract_blocks_marker already absorbs a Marker failure into
        # the fitz fallback, so a raise here is infrastructure (a
        # killed subprocess, a full disk), not a verdict on the file:
        # log it and leave the ref unjudged for the next pass.
        log.warning(
            "paper_hygiene: bodiless ref_id=%s extraction raised on %s: %s",
            rid,
            path,
            exc,
        )
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "deferred",
                reason=f"extraction raised: {str(exc)[:160]}",
                path=str(path),
            )
        )
    if not body.chunks:
        reason = "extractor returned no body chunks"
        fb = body.meta.get("extract_fallback_reason")
        if fb:
            reason += f" (fallback: {str(fb)[:120]})"
        if cand.empty_retries < 1:
            # First empty result: a transient Marker failure is possible,
            # so journal a retry marker and let the next pass run the
            # extractor once more. Bounded: the marker is counted per
            # (ref, sha), so a second empty result is terminal.
            return _settle(
                BodilessOutcome(
                    rid, sha, "extract_retry", reason=reason, path=str(path)
                )
            )
        return _settle(
            BodilessOutcome(
                rid,
                sha,
                "unreadable",
                reason=f"{reason}; empty after retry, flagged for OCR",
                path=str(path),
                needs_ocr=True,
            )
        )

    paper = PaperToWrite(
        title=cand.title or "",
        authors=[],
        year=None,
        provider=BODILESS_HEAL_SOURCE,
        paper_id=cand.paper_id,
        pdf_sha256=sha,
        content_hash=body.content_hash,
        pdf_pages_first=body.page_first,
        pdf_pages_last=body.page_last,
        pdf_role="main",
        pdf_storage_path=str(path),
        pdf_page_count=pages,
        pdf_size_bytes=path.stat().st_size,
        meta=body.meta,
        chunks=body.chunks,
    )
    with store.tx() as conn:
        written = register_aliases_and_maybe_upgrade(rid, paper, conn=conn)
        out = BodilessOutcome(
            rid,
            sha,
            "extracted",
            reason=(
                "fitz fallback body"
                if body.meta.get("extract_used_fallback")
                else ("body landed from another ingest first" if not written else "")
            ),
            chunks_written=len(body.chunks) if written else 0,
            path=str(path),
        )
        _journal_bodiless(store, cand, out, conn=conn)
        if written and body.spread:
            _journal_spread(store, rid, body.spread, path, conn=conn)
    log.info(
        "paper_hygiene: bodiless ref_id=%s extracted %d body chunk(s) from %s",
        rid,
        out.chunks_written,
        path,
    )
    return out


def heal_bodiless_ref(
    store: Store,
    ref_id: int,
    *,
    corpus_dirs: tuple[Path, ...] = (),
    force: bool = True,
    marker_timeout_s: float | None = BODILESS_MARKER_TIMEOUT_S,
    extractor: Callable[[Path, _BodilessCandidate], BodyExtraction] | None = None,
) -> BodilessOutcome | None:
    """Judge — and where possible heal — one named bodiless ref.

    The ``paper_reextract`` job's call (gr517423 slice 4): the same
    probe/extract/journal pipeline :func:`heal_bodiless_pdfs` runs per
    candidate, narrowed to a single ref with no extraction cap.
    ``force`` (default on — the caller asked for *this* ref) bypasses
    the per-sha verdict-event exclusion the unattended pass relies on,
    so a sha already judged once is re-extracted on demand. Returns
    ``None`` when the ref is not a current candidate (bodied, retired,
    pdf-less or not a paper) — the caller reports that shape; the ref
    is untouched.
    """
    cands = _bodiless_candidates(store, limit=1, ref_id=ref_id, force=force)
    if not cands:
        return None
    extract = extractor or _default_body_extractor(marker_timeout_s)
    return _heal_one_candidate(
        store,
        cands[0],
        corpus_dirs=corpus_dirs,
        dry_run=False,
        extract=extract,
        spend_extract=lambda: True,
    )


def heal_bodiless_pdfs(
    store: Store,
    *,
    corpus_dirs: tuple[Path, ...] = (),
    dry_run: bool = True,
    limit: int | None = None,
    extract_limit: int | None = None,
    marker_timeout_s: float | None = BODILESS_MARKER_TIMEOUT_S,
    extractor: Callable[[Path, _BodilessCandidate], BodyExtraction] | None = None,
) -> list[BodilessOutcome]:
    """Judge — and where possible heal — live papers that hold a PDF but no
    body text (gr453860 parts 2 and 3).

    The predicate is ``pdf_sha256 IS NOT NULL AND NOT has_body`` (no chunk
    at ``ord >= 0``; the ``ord < 0`` cards a stub carries do not count), the
    class :func:`requeue_stranded_fetches` cannot see (it keys on a NULL
    sha) and :func:`requeue_front_matter_only_papers` excludes by
    construction (it needs 1..N body chunks). Each candidate is judged in
    order, cheapest first, and the verdict is journalled as a
    ``ref_events`` row (:data:`BODILESS_HEAL_SOURCE`, ``event`` = the
    outcome, ``payload.pdf_sha256`` = the sha judged) so the candidate
    query skips it from then on — until a re-fetch lands a *different*
    file, which is judged afresh:

    1. ``preview`` — the newest ``fetch_ok`` came from an Elsevier leg
       (:data:`_PREVIEW_FETCH_SOURCES`): the stored PDF is the
       entitlement-limited one-page preview. Never re-extracted (that
       would mint a preview *body*, which looks done and is not); the
       entitlement fix re-fetches these through the markup leg.
    2. ``missing_file`` — the PDF resolves on no node:
       :func:`~precis.corpus_layout.resolve_local_pdf` finds nothing under
       this node's ``corpus_dirs`` and the ``pdf_locations`` ledger has no
       fresh row from another host (``Store.pdf_held_anywhere``). A file
       another node does hold is ``deferred`` here, not judged, so a
       single-runner pass on the wrong node cannot mis-file it.
    3. ``unreadable`` — the file does not open in PyMuPDF, has zero pages,
       or has no text layer on any page (``reason`` distinguishes the
       three: corrupt / empty / scanned). Also the verdict when Marker
       runs and returns no body chunk.
    4. ``extracted`` — otherwise the body leg re-runs over the stored file
       (:func:`precis.ingest.pipeline.extract_body`: Marker in a killable
       subprocess when ``marker_timeout_s`` is set, fitz fallback on a
       Marker failure, glyph-health forensics) and the chunks land through
       :func:`precis.ingest.db_writer.register_aliases_and_maybe_upgrade`
       — the same no-body branch a stub upgrade takes, so the healed ref is
       indistinguishable from one ingested normally (content_hash alias,
       body-owned meta, ``markup_refetch`` pin spent). The ref's own title
       and DOI are the article-spread target, so a healed multi-article PDF
       is trimmed like a fresh ingest and a non-``single`` verdict is
       journalled under ``ingest:spread`` (``multi-article`` tag on
       ``ambiguous``/``residual``). No metadata cascade and no network:
       the ref already has its identity.

    ``extract_limit`` caps step 4 per call (``None`` = unbounded;
    :func:`bodiless_extract_per_pass` supplies the unattended default);
    readable candidates past the cap are ``deferred`` and picked up next
    pass. A dry run (the default) performs steps 1-3's read-only probes
    and reports step-4 candidates as ``readable``, writing nothing.
    ``extractor`` is the Marker seam for tests, called ``(path, candidate)``.

    Returns one :class:`BodilessOutcome` per candidate considered, in
    ``ref_id`` order.
    """
    candidates = _bodiless_candidates(store, limit=limit)
    if not candidates:
        return []
    extract = extractor or _default_body_extractor(marker_timeout_s)
    extracted_n = 0

    def _spend_extract() -> bool:
        nonlocal extracted_n
        if extract_limit is not None and extracted_n >= extract_limit:
            return False
        extracted_n += 1
        return True

    outcomes = [
        _heal_one_candidate(
            store,
            cand,
            corpus_dirs=corpus_dirs,
            dry_run=dry_run,
            extract=extract,
            spend_extract=_spend_extract,
        )
        for cand in candidates
    ]

    if not dry_run:
        counts: dict[str, int] = {}
        for o in outcomes:
            counts[o.outcome] = counts.get(o.outcome, 0) + 1
        log.info(
            "paper_hygiene: bodiless PDFs judged %d — %s",
            len(outcomes),
            ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
        )
    return outcomes


# ---------------------------------------------------------------------------
# Partial bodies — held text that is only references / SI (gr464259)
# ---------------------------------------------------------------------------

#: ``ref_events.source`` of the partial-body verdicts. Events: ``refetch_queued``
#: (the ref's one re-fetch, payload carries the sha it was queued at),
#: ``terminal`` (stop; payload ``reason``). A ``terminal`` row excludes the ref
#: from every later pass, so the whole flow is at most one re-fetch.
PARTIAL_BODY_SOURCE = "heal:partial_body"

#: Open tag a ``terminal`` verdict puts on the ref so read-for-question
#: gates and operators can see "the held text is not the article body".
PARTIAL_BODY_TAG = "body:partial"

#: Share of a paper's body chunks that must be references or SI to call it
#: partial (Reto 2026-10-11: >= 90%).
PARTIAL_BODY_MIN_FRACTION = 0.9

#: A re-fetch is judged only this long after its ``fetch_ok`` (the watcher
#: ingests asynchronously), and abandoned if no fetch happens within the
#: timeout (no OA copy of the main article).
_PARTIAL_JUDGE_GRACE = timedelta(hours=6)
_PARTIAL_REFETCH_TIMEOUT = timedelta(days=7)

_SI_MARKER_RE = re.compile(
    r"supporting\s+information|supplementary\s+(?:information|material|data)"
    r"|electronic\s+supplementary|\b(?:figure|fig\.|table|scheme)\s+S\d+\b",
    re.IGNORECASE,
)
_MAIN_HEADING_RE = re.compile(
    r"^\W*(?:\d+[.)]?\s*|[IVX]+\.\s*)?"
    r"(?:introduction|results?(?:\s+and\s+discussion)?|discussion|conclusions?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PartialBodyVerdict:
    fraction: float
    kind: str  # "references" | "si" | "references+si"
    body_chunks: int


def classify_partial_body(
    chunks: Sequence[tuple[str, str, Sequence[str] | None]],
) -> PartialBodyVerdict | None:
    """Pure classifier over a paper's body chunks ``(chunk_kind, text,
    section_path)`` in ``ord`` order. Returns a verdict when at least
    :data:`PARTIAL_BODY_MIN_FRACTION` of them are bibliography or SI.

    A chunk is *references* when its kind says so. SI is judged per document
    first: the opening chunks carry an SI marker ("Supporting Information",
    "Figure S3", ...) and no chunk has an Introduction / Results /
    Discussion / Conclusion heading, so every non-reference chunk is SI. A
    document that fails that test still counts the individual chunks whose
    own opening text carries an SI marker.
    """
    n = len(chunks)
    if n == 0:
        return None
    refs = sum(1 for kind, _, _ in chunks if kind == "references")
    rest = [(t, sp) for kind, t, sp in chunks if kind != "references"]

    def _marked(text: str, sp: Sequence[str] | None) -> bool:
        return bool(_SI_MARKER_RE.search(text[:600] + " " + " ".join(sp or ())))

    def _main_heading(text: str, sp: Sequence[str] | None) -> bool:
        first = text.lstrip().splitlines()[0] if text.strip() else ""
        return any(_MAIN_HEADING_RE.match(h) for h in (*(sp or ()), first))

    si_doc = (
        bool(rest)
        and any(_marked(t, sp) for t, sp in rest[:3])
        and not any(_main_heading(t, sp) for t, sp in rest)
    )
    si = len(rest) if si_doc else sum(1 for t, sp in rest if _marked(t[:300], sp))
    frac = (refs + si) / n
    if frac < PARTIAL_BODY_MIN_FRACTION:
        return None
    kind = "references+si" if refs and si else ("references" if refs else "si")
    return PartialBodyVerdict(fraction=round(frac, 3), kind=kind, body_chunks=n)


@dataclass(frozen=True)
class PartialBodyOutcome:
    """One paper's step in :func:`heal_partial_body_papers`: ``refetch_queued``,
    ``terminal`` (flagged :data:`PARTIAL_BODY_TAG`, never touched again) or
    ``pending`` (re-fetch in flight, nothing done)."""

    ref_id: int
    outcome: str
    reason: str = ""
    fraction: float = 0.0

    def line(self) -> str:
        bits = [f"ref_id={self.ref_id}", self.outcome, f"{self.fraction:.0%}"]
        if self.reason:
            bits.append(f"({self.reason})")
        return "  ".join(bits)


def heal_partial_body_papers(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[PartialBodyOutcome]:
    """Bounded heal for papers whose held text is >= 90% references / SI.

    Per ref, at most ONE automatic re-fetch of the main article, reusing the
    ``meta.markup_refetch`` pin machinery of
    :func:`requeue_front_matter_only_papers` (the fetch claim admits a pinned
    ref despite its PDF; ``register_aliases_and_maybe_upgrade`` replaces the
    body only if the new one grows past its guard, and clears the pin
    either way):

    1. First sight: journal ``refetch_queued`` (``heal:partial_body``), clear
       the fetch backoff, stamp the pin, ``prio=1``.
    2. Later passes, while the ref is *still* partial: wait while the
       re-fetch is in flight; once it landed (a ``fetch_ok`` newer than the
       queue event by the judge grace) or the 7-day timeout passed, journal
       ``terminal`` with reason ``same_file`` (byte-identical re-fetch; the
       ingest fast path skipped it), ``still_partial`` or
       ``refetch_unavailable``, drop any leftover pin and tag the ref
       :data:`PARTIAL_BODY_TAG`.
    3. A ``terminal`` row excludes the ref from every future pass. A ref
       that became healthy is simply no longer a candidate.

    Dry run reports what would happen and writes nothing. Idempotent: a
    second pass over unchanged state does nothing.
    """
    sql = """
        SELECT r.ref_id, r.pdf_sha256, (r.meta ? 'markup_refetch') AS pinned
          FROM refs r
         WHERE r.kind = 'paper' AND r.retired_at IS NULL
           AND r.pdf_sha256 IS NOT NULL
           AND NOT EXISTS (
                 SELECT 1 FROM ref_events t
                  WHERE t.ref_id = r.ref_id AND t.source = %s
                    AND t.event = 'terminal')
           AND (
                 (SELECT count(*) FILTER (WHERE c.chunk_kind = 'references') * 2
                         >= count(*)
                    FROM chunks c WHERE c.ref_id = r.ref_id AND c.ord >= 0
                  HAVING count(*) > 0)
              OR EXISTS (SELECT 1 FROM chunks c
                          WHERE c.ref_id = r.ref_id AND c.ord BETWEEN 0 AND 2
                            AND c.text ~* %s)
           )
         ORDER BY r.ref_id
    """
    with store.pool.connection() as conn:
        # Postgres ARE spells a word boundary ``\y`` (``\b`` is backspace).
        si_pg = _SI_MARKER_RE.pattern.replace(r"\b", r"\y")
        cands = conn.execute(sql, (PARTIAL_BODY_SOURCE, si_pg)).fetchall()
    out: list[PartialBodyOutcome] = []
    now = datetime.now(UTC)
    for rid, sha, pinned in cands:
        rid = int(rid)
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_kind, text, section_path FROM chunks "
                "WHERE ref_id = %s AND ord >= 0 ORDER BY ord",
                (rid,),
            ).fetchall()
            queued = conn.execute(
                "SELECT ts, payload FROM ref_events WHERE ref_id = %s "
                "AND source = %s AND event = 'refetch_queued' "
                "ORDER BY event_id LIMIT 1",
                (rid, PARTIAL_BODY_SOURCE),
            ).fetchone()
            fetched_at = None
            if queued is not None:
                fetched_row = conn.execute(
                    "SELECT min(ts) FROM ref_events WHERE ref_id = %s "
                    "AND starts_with(source, 'fetcher:') AND event = 'fetch_ok' "
                    "AND ts > %s",
                    (rid, queued[0]),
                ).fetchone()
                fetched_at = fetched_row[0] if fetched_row else None
        verdict = classify_partial_body([(str(k), str(t), sp) for k, t, sp in rows])
        if verdict is None:
            continue
        sha = str(sha).strip()

        if queued is None:
            if pinned:
                continue  # someone else's re-fetch is in flight; don't stack
            if not dry_run:
                _queue_partial_refetch(store, rid, sha, verdict)
            out.append(
                PartialBodyOutcome(
                    rid, "refetch_queued", verdict.kind, verdict.fraction
                )
            )
        else:
            queued_ts, queued_payload = queued
            reason: str | None = None
            if fetched_at is not None and now - fetched_at >= _PARTIAL_JUDGE_GRACE:
                same = (queued_payload or {}).get("pdf_sha256") == sha
                reason = "same_file" if same else "still_partial"
            elif fetched_at is None and now - queued_ts >= _PARTIAL_REFETCH_TIMEOUT:
                reason = "refetch_unavailable"
            if reason is None:
                out.append(
                    PartialBodyOutcome(
                        rid, "pending", "re-fetch in flight", verdict.fraction
                    )
                )
                continue
            if not dry_run:
                with store.tx() as conn:
                    conn.execute(
                        "UPDATE refs SET meta = meta - 'markup_refetch' "
                        "WHERE ref_id = %s",
                        (rid,),
                    )
                    store.append_event(
                        rid,
                        source=PARTIAL_BODY_SOURCE,
                        event="terminal",
                        payload={
                            "reason": reason,
                            "pdf_sha256": sha,
                            "fraction": verdict.fraction,
                            "kind": verdict.kind,
                        },
                        conn=conn,
                    )
                    store.add_tag(
                        rid, Tag.open(PARTIAL_BODY_TAG), set_by="system", conn=conn
                    )
            out.append(PartialBodyOutcome(rid, "terminal", reason, verdict.fraction))
        if limit and len(out) >= limit:
            break
    if out and not dry_run:
        log.info("paper_hygiene: partial-body %d ref(s) acted on", len(out))
    return out


def _queue_partial_refetch(
    store: Store, ref_id: int, sha: str, verdict: PartialBodyVerdict
) -> None:
    with store.tx() as conn:
        conn.execute(
            "DELETE FROM ref_events WHERE ref_id = %s AND source LIKE 'fetcher:%%'",
            (ref_id,),
        )
        conn.execute(
            "UPDATE refs SET prio = 1, meta = meta || %s WHERE ref_id = %s",
            (
                Jsonb(
                    {
                        "prio_by": "acquire",
                        "markup_refetch": {
                            "at": datetime.now(UTC).isoformat(),
                            "reason": f"partial body ({verdict.kind})",
                            "body_chunks": verdict.body_chunks,
                        },
                    }
                ),
                ref_id,
            ),
        )
        store.append_event(
            ref_id,
            source=PARTIAL_BODY_SOURCE,
            event="refetch_queued",
            payload={
                "pdf_sha256": sha,
                "fraction": verdict.fraction,
                "kind": verdict.kind,
                "body_chunks": verdict.body_chunks,
            },
            conn=conn,
        )


# ---------------------------------------------------------------------------
# Spliced journal issues — flag what no title repair can fix (gr658690)
# ---------------------------------------------------------------------------


def flag_spliced_issue_papers(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[int]:
    """Flag junk-titled papers whose body is a spliced scanned journal issue.

    Some scanned-journal-issue PDFs ingest as ONE paper record containing
    several unrelated articles concatenated (gr658690: pa453299, pa453293 —
    distinct Nature Letters interleaved). No single correct title exists
    for such a record, so the title-repair cascade terminally fails and the
    owner queue used to receive a title-fix todo asking a human for a title
    that cannot exist. This pass detects the splice signature
    (:func:`precis.ingest.article_spread.detect_issue_splice` — repeated
    acknowledgement openers, a mid-stream title+byline restart, a
    mid-stream contents cluster; two of three required) on the stored body
    chunks of junk-titled live papers and journals it through
    :func:`precis.ingest.article_spread.note_issue_splice`
    (``ingest:spread`` / ``issue_splice`` event + the ``multi-article``
    tag), so :func:`raise_junk_title_papers` routes the paper to a split
    todo instead.

    Candidates are live papers with a junk title (the same
    placeholder/PII/garbage predicates the title-fix legs use — a
    real-titled paper is out of scope here) that don't carry the journal
    row yet. Detection is pure reads until a positive, so a clean corpus
    costs one title scan; a positive writes once and never again (the
    event row is the idempotency key). Returns the flagged ref_ids; a dry
    run returns what *would* be flagged without writing.
    """
    from precis.ingest.add import ARTICLE_SPREAD_SOURCE
    from precis.ingest.article_spread import (
        ISSUE_SPLICE_EVENT,
        detect_issue_splice,
        foreign_tail_ord,
        leading_foreign_ord,
        note_issue_splice,
    )

    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.title,
                   (SELECT min(d.id_value) FROM ref_identifiers d
                     WHERE d.ref_id = r.ref_id AND d.id_kind = 'doi') AS doi
              FROM refs r
             WHERE r.kind = 'paper'
               AND r.retired_at IS NULL
               AND r.human_verified_at IS NULL
               AND NOT EXISTS (
                     SELECT 1 FROM ref_events e
                      WHERE e.ref_id = r.ref_id
                        AND e.source = %s AND e.event = %s)
             ORDER BY r.ref_id
            """,
            (ARTICLE_SPREAD_SOURCE, ISSUE_SPLICE_EVENT),
        ).fetchall()

    flagged: list[int] = []
    for ref_id, title, doi in rows:
        t = (title or "").strip()
        # The Python predicates are the gate — no SQL length bound, since
        # filename/export junk legitimately runs long.
        if not (is_placeholder_title(t) or is_pii(t) or is_garbage_title(t)):
            continue
        if limit and len(flagged) >= limit:
            break
        rid = int(ref_id)
        chunks = store.chunks.list_chunks_for_ref(rid)
        # The gr515439 boundary: a leading foreign tail (the previous
        # article's references / acknowledgement) is not the paper's, so
        # the signals are measured from the article's own span — else the
        # mild variant (one dominant article + a stray prefix) reads as a
        # splice. Same read-only derivation :func:`note_issue_splice`
        # applies through :func:`mark_article_start` on the write path.
        # These candidates are junk-titled by construction, often with no
        # DOI — the identity anchor finds nothing, so the structural
        # boundary (:func:`foreign_tail_ord`, first article opening behind
        # a proven references tail) is the fallback (review td659685).
        start = (
            leading_foreign_ord(chunks, title=t, doi=doi)
            or foreign_tail_ord(chunks)
            or 0
        )
        if detect_issue_splice(chunks, start_ord=start) is None:
            continue
        flagged.append(rid)
        if not dry_run:
            note_issue_splice(store, rid)
    if flagged and not dry_run:
        log.info("paper_hygiene: flagged %d spliced-issue paper(s)", len(flagged))
    return flagged


# ---------------------------------------------------------------------------
# Metadata hygiene counters (read-only)
# ---------------------------------------------------------------------------

#: Default cap on how many authored papers :func:`metadata_hygiene_stats`
#: walks in Python to count junk author entries (the one counter
#: :func:`is_junk_author_name` — a pure-Python check — can't do in SQL).
#: The other counters are single aggregate queries and scan the whole
#: corpus regardless.
_JUNK_SAMPLE_LIMIT_DEFAULT = 5000

# A save-as / "print to PDF" stamp leaking a filename into the title
# field: "Microsoft Word - manuscript_v3.docx", a trailing document
# extension left over from an extractor that fell back to the file's
# ``/Title`` field, InDesign's ``.indd``. Anchored to the start/end of
# the (stripped) string, not a substring match — a genuine title that
# happens to end in ".pdf" as prose wouldn't trip this, but nothing in
# a real title does.
_MS_WORD_STAMP_RE = re.compile(r"^microsoft\s+word\s*-", re.IGNORECASE)
_FILENAME_EXT_RE = re.compile(r"\.(docx?|pdf|indd)$", re.IGNORECASE)

# Elsevier's PII (Publisher Item Identifier) stamp, e.g.
# "PII: S0021-9797(20)31234-5" — leaks in when a scraper grabs the
# running header instead of the title block.
_PII_STAMP_RE = re.compile(r"^pii:?\s*s\d", re.IGNORECASE)

# A title that's nothing but a bare DOI — the extractor found an
# identifier but no title text.
_DOI_ONLY_RE = re.compile(r"^doi\s*:\s*10\.\d", re.IGNORECASE)

# Bare extraction placeholders — matched against the *whole* string
# (after stripping trailing punctuation), not a substring, so a real
# title mentioning "no job name" in a sentence wouldn't trip this
# (extremely unlikely, but the same conservatism as
# :func:`~precis.utils.authors.is_junk_author_name`).
_FILENAME_PLACEHOLDER_STOPWORDS = frozenset(
    {
        "untitled",
        "untitled document",
        "no job name",
    }
)


def is_filename_like_title(title: str) -> bool:
    """True when *title* is an obvious filename/extraction artifact.

    Catches the junk that leaks through PDF/DOCX metadata scraping when
    the extractor falls back to the file's ``/Title`` field (often the
    original filename) or a bare placeholder: a Word "save as" stamp
    ("Microsoft Word - manuscript_v3.docx"), a trailing document
    extension (``.docx`` / ``.doc`` / ``.pdf`` / ``.indd``), a bare
    "Untitled" / "No Job Name" placeholder, an Elsevier PII stamp
    ("PII: S0021-9797(20)31234-5"), or a title that's nothing but a DOI
    string ("doi:10.1016/..."). Conservative — every pattern anchors to
    the start or end of the (stripped) string, not a substring, so a
    genuine title never trips this by coincidence. Blank input is not
    considered filename-like (that's a *missing*-title signal, a
    different metric). Pure — never raises. Sibling to
    :func:`~precis.utils.authors.is_junk_author_name`.
    """
    s = title.strip()
    if not s:
        return False
    if _MS_WORD_STAMP_RE.match(s):
        return True
    if _FILENAME_EXT_RE.search(s):
        return True
    if _PII_STAMP_RE.match(s):
        return True
    if _DOI_ONLY_RE.match(s):
        return True
    if s.strip(".,:;- ").lower() in _FILENAME_PLACEHOLDER_STOPWORDS:
        return True
    return False


def _pct(numerator: int, denominator: int) -> float:
    return round(100.0 * numerator / denominator, 1) if denominator else 0.0


@dataclass
class MetadataHygieneStats:
    """Corpus-quality counters for ``kind='paper'`` metadata — pure read,
    no remediation (see :func:`metadata_hygiene_stats`)."""

    total_papers: int = 0
    authored_papers: int = 0
    structured_authors_papers: int = 0
    entry_type_papers: int = 0
    journal_papers: int = 0
    heuristic_source_papers: int = 0
    junk_author_entries: int = 0
    junk_sample_papers: int = 0
    junk_sample_bounded: bool = False
    filename_like_titles: int = 0
    title_sample_papers: int = 0
    title_sample_bounded: bool = False

    @property
    def structured_authors_pct(self) -> float:
        """% of *authored* papers whose author list is fully structured
        (every entry has non-blank ``given``+``family``)."""
        return _pct(self.structured_authors_papers, self.authored_papers)

    @property
    def entry_type_pct(self) -> float:
        return _pct(self.entry_type_papers, self.total_papers)

    @property
    def journal_pct(self) -> float:
        return _pct(self.journal_papers, self.total_papers)


def metadata_hygiene_stats(
    store: Store, *, junk_sample_limit: int = _JUNK_SAMPLE_LIMIT_DEFAULT
) -> MetadataHygieneStats:
    """Corpus-quality visibility for the author-format-drift backfill.

    Pure read over ``refs`` (``kind='paper' AND retired_at IS NULL``); makes
    no writes. Counts:

    * ``structured_authors_papers`` / ``_pct`` — of the *authored* papers
      (non-empty ``authors``), how many have every entry in the canonical
      ``{"given", "family"}`` shape vs. still carrying a flat ``{"name"}``
      (or a mix).
    * ``entry_type_papers`` / ``_pct``, ``journal_papers`` / ``_pct`` — of
      *all* papers, how many carry ``meta.entry_type`` / ``meta.journal``
      (stamped by :func:`precis.ingest.paper_meta_enrich.enrich_paper`).
    * ``heuristic_source_papers`` — papers whose current authors came from
      the no-network comma-split heuristic (``meta.authors_source ==
      'heuristic'``) rather than a resolved Crossref record — the backlog
      still awaiting real resolution.
    * ``junk_author_entries`` — count of individual author entries
      :func:`~precis.utils.authors.is_junk_author_name` flags (an email,
      a section heading, a mis-split affiliation). :func:`is_junk_author_name`
      is pure Python, so this counter walks authored papers row-by-row
      rather than aggregating in SQL like the others; ``junk_sample_papers``
      /  ``junk_sample_bounded`` record how many papers were actually
      walked and whether the corpus was larger than ``junk_sample_limit``
      (default 5000) — a bounded sample, not a full-corpus count, in that
      case.
    * ``filename_like_titles`` — count of papers whose title
      :func:`is_filename_like_title` flags (a "Microsoft Word - ..."
      save-as stamp, a trailing ``.docx``/``.pdf`` extension, a bare
      "Untitled" placeholder, a PII stamp, a bare DOI). Same
      bounded-sample-walk shape as ``junk_author_entries`` (pure Python,
      can't aggregate in SQL); ``title_sample_papers`` /
      ``title_sample_bounded`` record the walk's extent. Unlike the
      author-junk sample, this one isn't restricted to *authored*
      papers — a filename-title stub commonly has no authors either.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT "
            "  count(*) AS total, "
            "  count(*) FILTER ("
            "    WHERE jsonb_array_length(coalesce(r.authors, '[]'::jsonb)) > 0"
            "  ) AS authored, "
            "  count(*) FILTER ("
            "    WHERE jsonb_array_length(coalesce(r.authors, '[]'::jsonb)) > 0"
            "      AND NOT EXISTS ("
            "        SELECT 1 FROM jsonb_array_elements(r.authors) a "
            "        WHERE NOT ("
            "          coalesce(a->>'given', '') <> '' "
            "          AND coalesce(a->>'family', '') <> ''"
            "        )"
            "      )"
            "  ) AS structured, "
            "  count(*) FILTER (WHERE r.meta ? 'entry_type') AS with_entry_type, "
            "  count(*) FILTER (WHERE r.meta ? 'journal') AS with_journal, "
            "  count(*) FILTER ("
            "    WHERE r.meta->>'authors_source' = 'heuristic'"
            "  ) AS heuristic_source "
            "FROM refs r "
            "WHERE r.kind = 'paper' AND r.retired_at IS NULL"
        ).fetchone()
    assert row is not None
    total, authored, structured, with_entry_type, with_journal, heuristic = (
        int(n) for n in row
    )

    with store.pool.connection() as conn:
        sample_rows = conn.execute(
            "SELECT authors FROM refs "
            "WHERE kind = 'paper' AND retired_at IS NULL "
            "  AND jsonb_array_length(coalesce(authors, '[]'::jsonb)) > 0 "
            "ORDER BY ref_id "
            "LIMIT %s",
            (junk_sample_limit + 1,),
        ).fetchall()
    bounded = len(sample_rows) > junk_sample_limit
    sample_rows = sample_rows[:junk_sample_limit]

    junk = 0
    for (authors_raw,) in sample_rows:
        entries = authors_raw if isinstance(authors_raw, list) else []
        for entry in entries:
            name = author_display(entry)
            if name and is_junk_author_name(name):
                junk += 1

    with store.pool.connection() as conn:
        title_rows = conn.execute(
            "SELECT title FROM refs "
            "WHERE kind = 'paper' AND retired_at IS NULL "
            "  AND title IS NOT NULL AND btrim(title) <> '' "
            "ORDER BY ref_id "
            "LIMIT %s",
            (junk_sample_limit + 1,),
        ).fetchall()
    title_bounded = len(title_rows) > junk_sample_limit
    title_rows = title_rows[:junk_sample_limit]

    filename_like = sum(
        1 for (title,) in title_rows if title and is_filename_like_title(title)
    )

    return MetadataHygieneStats(
        total_papers=total,
        authored_papers=authored,
        structured_authors_papers=structured,
        entry_type_papers=with_entry_type,
        journal_papers=with_journal,
        heuristic_source_papers=heuristic,
        junk_author_entries=junk,
        junk_sample_papers=len(sample_rows),
        junk_sample_bounded=bounded,
        filename_like_titles=filename_like,
        title_sample_papers=len(title_rows),
        title_sample_bounded=title_bounded,
    )


def requeue_placeholder_title_papers(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[int]:
    """Re-arm ``paper_meta_enrich`` over papers stuck at the no-title sentinel.

    A DOI-only acquire (``Store.acquire_paper_stub``) mints its stub with
    :data:`precis.identity.PLACEHOLDER_TITLE` and a NULL year, because at
    mint time only the identifier is known. Filling those in is
    ``paper_meta_enrich``'s job — but until it was taught to write
    ``refs.title``/``refs.year`` it normalized Crossref's answer, kept the
    journal/ISSN/abstract/byline out of it, and dropped the title. The row
    then pinned itself shut: that pass stamps ``meta.authors_resolved_at``
    on every ref it visits, hit or miss, and claims only rows where the
    stamp is NULL, so a once-visited ref is never reconsidered.

    The heal is therefore just the stamp: delete it, and the ref re-enters
    :func:`precis.workers.paper_meta_enrich._claim_batch` on the next pass
    (hourly by default), which now fills the title. Nothing is fetched
    here — the re-fetch is the worker's, under its existing rate budget.

    Since the claim learned its bounded placeholder-recovery leg
    (gr658887 — a stamped placeholder whose ``meta.title_recovery_v`` is
    below the current version re-enters on its own, then pins out), the
    residual need for this is an *extra* re-arm beyond the one the
    version already grants: a still-blank dead end an operator wants
    retried now rather than after the next capability bump.

    Only papers carrying a DOI are selected: a DOI-less placeholder has
    nothing for Crossref to resolve, so re-arming it would burn a claim
    slot to reach the same no-op. Those rows need a human or a fresh
    identifier and are left alone (``metadata_hygiene_stats`` still counts
    them).

    A ``paper_reconcile``/``title_backfill_queued`` breadcrumb records the
    re-arm, so ``view='log'`` shows why a long-settled ref was visited
    twice. Returns the ref_ids selected; a dry run returns what it *would*
    act on without writing.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'paper'
               AND r.retired_at IS NULL
               AND (r.title IS NULL OR btrim(r.title) IN ('', %s))
               AND r.meta ? 'authors_resolved_at'
               AND EXISTS (
                     SELECT 1 FROM ref_identifiers ri
                      WHERE ri.ref_id = r.ref_id AND ri.id_kind = 'doi'
                   )
             ORDER BY r.ref_id
            """,
            (PLACEHOLDER_TITLE,),
        ).fetchall()
    candidates = [int(r[0]) for r in rows]
    if limit:
        candidates = candidates[:limit]

    if not dry_run:
        for ref_id in candidates:
            with store.tx() as conn:
                conn.execute(
                    "UPDATE refs SET meta = meta - 'authors_resolved_at' "
                    "WHERE ref_id = %s",
                    (ref_id,),
                )
                store.append_event(
                    ref_id,
                    source="paper_reconcile",
                    event="title_backfill_queued",
                    payload={"reason": "placeholder title"},
                    conn=conn,
                )
        log.info(
            "requeue_placeholder_title_papers: re-armed %d paper(s)",
            len(candidates),
        )
    return candidates


# ---------------------------------------------------------------------------
# Body-split flag — OCR-concatenated multi-article bodies (gr658650)
# ---------------------------------------------------------------------------

#: Open tag a flagged ref carries: its held body is (likely) 2+ unrelated
#: articles concatenated by a scanned bound-journal-issue ingest, so no
#: single honest title exists — title repair genuinely cannot fix it.
#: No existing body op can partition a concatenation either:
#: ``split_body`` / ``move_body_to`` move the WHOLE body to one ref
#: (precis-paper-ref-help), so running them here would strand the other
#: article(s); the repair is a partition op that does not exist yet.
#: Deliberately NOT in
#: ``store._body_predicate.UNUSABLE_BODY_TAGS`` — the text is usable, it
#: just belongs to more than one paper.
BODY_SPLIT_TAG = "body:needs_split"

#: Total body chunks below which a split verdict is not attempted —
#: concatenations run to dozens of chunks; a short body cannot show the
#: partway-divergence signature.
_SPLIT_MIN_CHUNKS = 12
#: Fraction of body chunks that must carry KeyBERT keywords before the
#: divergence signal is trusted (the ``chunk_keywords`` backlog may not
#: have reached this ref yet — an unlabelled body is unjudgeable, not
#: divergent; cf. ``toc_db._KEYWORD_COVERAGE_MIN``).
_SPLIT_MIN_COVERAGE = 0.5
#: Each side of the sharpest boundary must hold at least this many body
#: chunks — a 1-2 chunk run is a section break or boilerplate, not an
#: article boundary.
_SPLIT_MIN_SIDE_CHUNKS = 3
#: ... and at least this many of them must carry keywords, else that
#: side is unjudgeable.
_SPLIT_MIN_SIDE_KEYED = 2
#: A boundary this sharp — near-zero union-keyword Jaccard between the
#: sequential sides — is the multi-article fingerprint. Sections of one
#: genuine paper keep sharing its core terms, so their sequential
#: overlap stays well above this.
_SPLIT_MAX_BOUNDARY_JACCARD = 0.05

#: How far around the flagged boundary the paper's own title/byline may
#: repeat for the SI-restart read (:func:`_si_restart_at_boundary`): the
#: keyword break can fall a chunk or two before the SI title page (the
#: page's title terms still overlap the main text) or right at it.
_SI_RESTART_WINDOW = 3

#: A repeated opening line only counts as a title/byline repeat when it
#: is substantial — short furniture (a running journal head, a section
#: label) repeats anywhere and proves nothing.
_SI_RESTART_MIN_LINE_CHARS = 20
_SI_RESTART_MIN_LINE_WORDS = 4

#: Markup tags on a chunk line — stripped before the repeat comparison so
#: a ``<sup>a</sup>`` on one rendering of the byline can't defeat it.
_TAG_RE = re.compile(r"<[^>]+>")


def _si_norm(text: str) -> str:
    """Tag-stripped :func:`_norm` — the repeat comparison's text fold."""
    return _norm(_TAG_RE.sub(" ", text))


def _si_restart_at_boundary(body: Sequence[tuple[int, str]], boundary_ord: int) -> bool:
    """The flagged boundary is the paper's own Supporting Information, not
    a second article (gr813485).

    ``body`` is ``(ord, text)`` for the ref's body chunks in reading
    order. The keyword-divergence verdict alone cannot tell "paper + its
    own SI" from "two unrelated articles": an SI's tables and figures
    share no KeyBERT terms with the main text, so a paper whose PDF ends
    in its Supporting Information reads as a sharp partway break. Two
    legs together make the call, both required:

    * the paper's own opening repeats at the boundary — a substantial
      line from the body's first chunks (the title or the byline) appears
      again in a chunk within :data:`_SI_RESTART_WINDOW` ords of the
      boundary. An SI title page restates the paper's title and byline;
      a second, unrelated article never repeats them.
    * the run from that repeat onward is SI-shaped — a chunk at or after
      the repeat opens with an SI marker (:data:`_SI_MARKER_RE`: a
      "Supporting Information" heading, "Table S1", "Figure S2", ...).
      Without this leg a running head repeating near a genuine splice
      boundary would suppress the verdict.
    """
    opening = {
        n
        for _, text in body[:3]
        for ln in text.splitlines()
        if len(ln.split()) >= _SI_RESTART_MIN_LINE_WORDS
        and len(n := _si_norm(ln)) >= _SI_RESTART_MIN_LINE_CHARS
    }
    if not opening:
        return False
    repeat_ord: int | None = None
    for ord_, text in body:
        if (
            not boundary_ord - _SI_RESTART_WINDOW
            <= ord_
            <= (boundary_ord + _SI_RESTART_WINDOW)
        ):
            continue
        normed = _si_norm(text)
        if any(n in normed for n in opening):
            repeat_ord = ord_ if repeat_ord is None else min(repeat_ord, ord_)
    if repeat_ord is None:
        return False
    return any(
        _SI_MARKER_RE.search(text[:300]) for ord_, text in body if ord_ >= repeat_ord
    )


@dataclass(frozen=True)
class BodySplitVerdict:
    """One paper's sharpest sequential topic boundary (gr658650).

    ``boundary_ord`` is the first ord of the second run; ``jaccard`` is
    the keyword overlap across the boundary (≈0 for unrelated articles).
    """

    boundary_ord: int
    left_chunks: int
    right_chunks: int
    jaccard: float

    def line(self) -> str:
        return (
            f"ord {self.boundary_ord} ({self.left_chunks} + "
            f"{self.right_chunks} chunks, jaccard {self.jaccard:.2f})"
        )


def classify_body_split(
    chunk_keywords: Sequence[tuple[int, Sequence[str] | None]],
) -> BodySplitVerdict | None:
    """Pure divergence check: does the body read as 2+ concatenated articles?

    ``chunk_keywords`` is ``(ord, keywords)`` for the ref's body chunks
    (``ord >= 0``) in reading order — the same ``chunks.keywords``
    KeyBERT labels the ``view='toc'`` cluster breakdown segments by. A
    scanned bound-journal issue can ingest as one ref what is really the
    tail/bulk of 2-4 unrelated articles (OCR bleed-through concatenation,
    gr658650): title repair cannot assign one honest title to those, and
    mis-repairing pastes one article's name over a foreign body. The
    signature is a *partway* topic break — a boundary partway through the
    chunk sequence where the keyword sets on either side stop
    overlapping entirely while both sides carry real mass.

    Verdict when all hold:

    * at least :data:`_SPLIT_MIN_CHUNKS` body chunks and keyword coverage
      ≥ :data:`_SPLIT_MIN_COVERAGE`;
    * some boundary with ≥ :data:`_SPLIT_MIN_SIDE_CHUNKS` chunks (≥
      :data:`_SPLIT_MIN_SIDE_KEYED` of them keyword-carrying) on each
      side, whose union-keyword Jaccard is ≤
      :data:`_SPLIT_MAX_BOUNDARY_JACCARD`. The sharpest such boundary
      wins; ties take the earliest.

    Conservative: ``None`` (no confident boundary) is the common case and
    leaves the paper on the normal title-fix route. The keyword signal
    alone cannot tell a second article from the paper's own Supporting
    Information restarting at the break — :func:`_body_split_verdict`
    applies that text read (:func:`_si_restart_at_boundary`, gr813485)
    before any caller acts on a verdict.
    """
    n = len(chunk_keywords)
    if n < _SPLIT_MIN_CHUNKS:
        return None
    keyed = [list(k or ()) for _, k in chunk_keywords]
    if sum(1 for k in keyed if k) / n < _SPLIT_MIN_COVERAGE:
        return None
    keyed_prefix = [0] * (n + 1)
    for i, k in enumerate(keyed):
        keyed_prefix[i + 1] = keyed_prefix[i] + (1 if k else 0)
    sets = [set(k) for k in keyed]
    # ``suffix[i]`` = union of keyword sets over chunks [i:], so each
    # boundary's right side is O(1) to combine with the running left
    # union.
    suffix: list[set[str]] = [set() for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] | sets[i]
    # The loop adds ``sets[i - 1]`` per boundary, so seed the chunks
    # before the first boundary's predecessor.
    left: set[str] = set().union(*sets[: _SPLIT_MIN_SIDE_CHUNKS - 1])
    best: BodySplitVerdict | None = None
    for i in range(_SPLIT_MIN_SIDE_CHUNKS, n - _SPLIT_MIN_SIDE_CHUNKS + 1):
        left |= sets[i - 1]
        if (
            keyed_prefix[i] < _SPLIT_MIN_SIDE_KEYED
            or keyed_prefix[n] - keyed_prefix[i] < _SPLIT_MIN_SIDE_KEYED
        ):
            continue
        right = suffix[i]
        union = left | right
        jac = (len(left & right) / len(union)) if union else 1.0
        if jac > _SPLIT_MAX_BOUNDARY_JACCARD:
            continue
        cand = BodySplitVerdict(
            boundary_ord=int(chunk_keywords[i][0]),
            left_chunks=i,
            right_chunks=n - i,
            jaccard=round(jac, 3),
        )
        if best is None or cand.jaccard < best.jaccard:
            best = cand
    return best


def _body_split_verdict(store: Store, ref_id: int) -> BodySplitVerdict | None:
    """Run :func:`classify_body_split` over the ref's stored body chunks.

    A sharp boundary is not a split when it is the paper's own Supporting
    Information starting over (gr813485): :func:`_si_restart_at_boundary`
    reads the boundary region's text for the two-legged SI signature —
    the keyword break alone cannot tell "paper + its SI" from two
    unrelated articles, and filing the split ask for the paper's own SI
    stalls a record that needs no partition.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ord, keywords, text FROM chunks "
            "WHERE ref_id = %s AND ord >= 0 ORDER BY ord",
            (ref_id,),
        ).fetchall()
    verdict = classify_body_split([(int(o), k) for o, k, _ in rows])
    if verdict is not None and _si_restart_at_boundary(
        [(int(o), str(t or "")) for o, _, t in rows], verdict.boundary_ord
    ):
        log.info(
            "paper_hygiene: ref_id=%s split boundary at ord %s not filed — "
            "the paper's own supporting information restarts there",
            ref_id,
            verdict.boundary_ord,
        )
        return None
    return verdict


#: Tag + ``meta.source`` marking a "fix this paper's title" human todo.
TITLE_FIX_TAG = TITLE_REVIEW.tag
TITLE_FIX_SOURCE = TITLE_REVIEW.source
#: A junk-titled paper younger than this is left to ingest/enrich first.
_TITLE_FIX_GRACE_DAYS = 3

#: ``meta.title_repair_v`` stamp written when the repair cascade below has
#: definitively failed a paper — bump it when the cascade learns a new trick
#: and the stamped backlog should get one more attempt. Without the stamp the
#: daily pass would re-burn registry lookups on titles it already proved it
#: cannot fix (transient failures — timeouts, rate limits — are left
#: unstamped so the next pass retries them). v2 re-armed the v1-stamped
#: backlog for two tricks — folding a stub into the live owner of its
#: recovered DOI (``_merge_into_doi_owner``, gr658635), and diverting
#: OCR-concatenated multi-article bodies to the body-split route before
#: any registry lookup (gr658650). v3 adds the front-matter leg
#: (gr658887): the whole pre-v3 backlog was stamped before the leg
#: existed, and the bump is what re-arms those papers for exactly one
#: fresh attempt — a stale stamp must not exclude them from the only leg
#: that can fix them.
#: v4 scans later opening chunks and reads publisher citation and SI notices.
_TITLE_REPAIR_VERSION = 4

#: ``meta.front_matter_v`` stamp written once :func:`_apply_front_matter`
#: has mined a paper's chunk-0 byline/date at the current parser version —
#: bump it when :mod:`precis.ingest.front_matter` learns to read more of
#: the cover so the already-swept backlog gets one more pass. Deliberately
#: separate from :data:`_TITLE_REPAIR_VERSION`: that stamp gates *network*
#: re-resolution, while this one gates a free SQL-side re-parse — reaching
#: the stamped-failure backlog through
#: :func:`repair_front_matter_metadata` instead of re-burning the registry
#: lookups the title stamp exists to prevent.
_FRONT_MATTER_VERSION = 1

#: ``meta.entry_type`` values that are articles (Crossref vocabulary —
#: journal/conference papers and preprints). The junk-title rules are
#: article-title rules: a dissertation's "Front Matter", a proceedings
#: volume's "Table of Contents" or a component's export name are real
#: titles for those document types, not junk. Papers whose entry_type is
#: set to a NON-article value are skipped by the junk-title detector
#: passes entirely (gr515227 scope add); an unset entry_type still
#: files — un-enriched papers are presumed articles.
_ARTICLE_ENTRY_TYPES: frozenset[str] = frozenset(
    {"article", "journal-article", "proceedings-article", "posted-content"}
)

#: Miss reasons that mean "retry next pass", not "unfixable".
_TRANSIENT_MISS_REASONS = frozenset(
    {"crossref-timeout", "s2-timeout", "openalex-timeout", "error"}
)

#: Open tag + ``meta.source`` marking a "split this paper record into one
#: record per article" human todo — shared by the two split routes:
#: spliced scanned journal issues (gr658690) and OCR-concatenated
#: multi-article bodies (gr658650), the divergence-detected sibling of
#: :data:`TITLE_FIX_TAG` / :data:`TITLE_FIX_SOURCE`. No title assignment
#: can fix either class.
SPLIT_FIX_TAG = "paper-needs-split"
SPLIT_FIX_SOURCE = "paper_hygiene:split"


@dataclass
class TitleRepairOutcome:
    """What the repair pass did (or concluded) for one junk-titled paper."""

    ref_id: int
    action: str  # 'markup' | 'crossref' | 'openalex' | 'title' | 'front-matter' | 'merged' | 'split' | 'parked' | 'failed' | 'skipped'
    detail: str = ""
    new_title: str = ""

    def line(self) -> str:
        got = f" -> {self.new_title[:60]}" if self.new_title else ""
        return f"[{self.action}] #{self.ref_id} {self.detail}{got}"


def _open_title_fix_todo_ids(store: Store, ref_id: int, *, conn: Any) -> list[int]:
    """Title-fix todos for *ref_id* that are still open (no terminal STATUS).

    Every terminal value — ``done`` but also the human's closed
    non-done verdicts (``won't-do`` / ``auto-timeout``, the
    :data:`precis.todo.TERMINAL_TODO_STATUSES` set) — excludes the
    todo: the repair resolve and the body-split reroute flip only open
    todos, never rewriting a verdict a human already recorded."""
    from precis.todo import terminal_todo_sql

    rows = conn.execute(
        "SELECT t.ref_id FROM refs t "
        "WHERE t.kind = 'todo' AND t.retired_at IS NULL "
        "  AND t.meta->>'source' = %s AND t.meta->>'paper_ref_id' = %s "
        "  AND NOT EXISTS ("
        "        SELECT 1 FROM ref_tags rt JOIN tags tg USING (tag_id) "
        "         WHERE rt.ref_id = t.ref_id AND tg.namespace = 'STATUS' "
        f"           AND tg.value IN {terminal_todo_sql()})",
        (TITLE_FIX_SOURCE, str(ref_id)),
    ).fetchall()
    return [int(r[0]) for r in rows]


def _close_title_fix_todos(
    store: Store, ref_id: int, *, conn: Any, how: str, new_title: str
) -> int:
    """Resolve this paper's open title-fix todos — the repair just did what
    they asked. Returns how many were closed."""
    closed = int(TITLE_REVIEW.remove(store, str(ref_id), conn=conn))
    for todo_id in _open_title_fix_todo_ids(store, ref_id, conn=conn):
        store.add_tag(
            todo_id,
            Tag.closed("STATUS", "done"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        store.append_event(
            todo_id,
            source=TITLE_FIX_SOURCE,
            event="auto_resolved",
            payload={"how": how, "title": new_title[:200]},
            conn=conn,
        )
        closed += 1
    return closed


def close_resolved_title_fix_todos(
    store: Store, *, dry_run: bool = True, limit: int | None = None
) -> list[int]:
    """Auto-close open title-fix todos whose paper title is no longer junk.

    An async enrich/Crossref pass (or a human edit) can fix the title after
    the todo was filed; nothing re-checked it, so triage burned cycles on
    papers that were already correct (gr658659). Closes (``STATUS:done`` +
    ``auto_resolved`` event) every open todo whose paper is retired,
    human-verified, or carries a title that is neither placeholder, PII nor
    garbage. Returns the paper ref_ids whose todos were (or, dry-run, would
    be) closed.

    "Open" is the shared terminal predicate (:func:`terminal_todo_sql` —
    no ``done`` / ``won't-do`` / ``auto-timeout`` STATUS), applied in the
    SELECT *before* ``limit``: a todo a human already closed non-done can
    never be auto-closed by :func:`_close_title_fix_todos`, so without the
    filter it would be selected, reported as closed and re-selected every
    pass — consuming the cap and starving genuinely open todos.
    """
    from precis.todo import terminal_todo_sql

    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT r.ref_id, r.title, "
            "       (r.retired_at IS NOT NULL OR r.human_verified_at IS NOT NULL) "
            "  FROM refs t "
            "  JOIN refs r ON r.kind = 'paper' "
            "             AND ((t.meta->>'source' = %s AND r.ref_id::text = t.meta->>'paper_ref_id') "
            "               OR (t.meta->>'source' = %s AND (t.meta->'review_rows') ? r.ref_id::text)) "
            " WHERE t.kind = 'todo' AND t.retired_at IS NULL "
            "   AND NOT EXISTS ("
            "        SELECT 1 FROM ref_tags rt JOIN tags tg USING (tag_id) "
            "         WHERE rt.ref_id = t.ref_id AND tg.namespace = 'STATUS' "
            f"           AND tg.value IN {terminal_todo_sql()}) "
            " ORDER BY r.ref_id",
            (TITLE_FIX_SOURCE, TITLE_REVIEW.batch_source),
        ).fetchall()
    resolved: list[tuple[int, str]] = []
    for ref_id, title, settled in rows:
        t = (title or "").strip()
        if settled or not (is_placeholder_title(t) or is_pii(t) or is_garbage_title(t)):
            resolved.append((int(ref_id), t))
    if limit:
        resolved = resolved[:limit]
    if dry_run:
        return [r[0] for r in resolved]
    for ref_id, t in resolved:
        with store.tx() as conn:
            _close_title_fix_todos(
                store, ref_id, conn=conn, how="title-no-longer-junk", new_title=t
            )
    if resolved:
        log.info(
            "close_resolved_title_fix_todos: closed todos for %d paper(s)",
            len(resolved),
        )
    return [r[0] for r in resolved]


def _stamp_title_repair_failed(
    store: Store, ref_id: int, *, reasons: list[str]
) -> None:
    """Mark *ref_id* as attempted-and-failed at the current repair version."""
    with store.tx() as conn:
        store.update_paper_fields(
            ref_id,
            meta_patch={"title_repair_v": _TITLE_REPAIR_VERSION},
            source=TITLE_FIX_SOURCE,
            conn=conn,
        )
        store.append_event(
            ref_id,
            source=TITLE_FIX_SOURCE,
            event="title_repair_failed",
            payload={"reasons": reasons},
            conn=conn,
        )


#: Trigram-similarity floor between a registry title and the DOI owner's
#: title for the repair pass to fold a junk stub into it. Matches the
#: ``merge_into`` door's floor (``handlers.paper._MERGE_TITLE_SIM_FLOOR``).
_DOI_OWNER_MERGE_SIM = 0.85

#: Sim floor that lets a missing year on either side through the merge
#: gate — matches the ``merge_into`` door's ``_MERGE_UNKNOWN_YEAR_SIM``.
_DOI_OWNER_MERGE_UNKNOWN_YEAR_SIM = 0.95


def _doi_human_suppressed(conn: Any, ref_id: int, doi: str) -> bool:
    """``True`` when a human suppression record rejects *doi* on the ref —
    the merge-side mirror of ``apply_resolution``'s cleared-scheme guard.

    ``meta.cleared_identifiers.doi`` closes the whole scheme to machine
    writes (gr515246); ``meta.dropped_identifiers.doi`` closes just the
    removed (scheme, value) pair (gr517591). Either means the recovered
    DOI is an identifier a person took off this ref.
    """
    from precis.store._identifiers_ops import (
        _cleared_schemes,
        _dropped_pairs,
        _normalise_identifier,
    )

    return "doi" in _cleared_schemes(conn, ref_id) or _normalise_identifier(
        "doi", doi
    ) in _dropped_pairs(conn, ref_id).get("doi", set())


def _merge_into_doi_owner(
    store: Store, ref: Any, res: Any, *, dry_run: bool
) -> TitleRepairOutcome | None:
    """Fold a junk stub into the live paper already holding its DOI (gr658635).

    A registry hit whose DOI another live paper owns — or whose Wiley
    anie/ange twin DOI (``identity.doi_twins``) it owns — means the stub is
    a duplicate the ingest failed to link: writing the DOI would collide, so
    the true fix is ``merge_into`` the owner. Gated like that door — the
    registry title must corroborate the owner's title/year/byline under the
    same floors (``_DOI_OWNER_MERGE_SIM`` / ``_DOI_OWNER_MERGE_UNKNOWN_YEAR_SIM``)
    — so a wrong DOI never retires a live paper. Only reached on a hit that
    already passed the resolver's formula/edition/zero-overlap body guards
    (``_resolve_by_title`` emits ``recovered-doi-owned-by-*`` last).
    ``None`` = no other owner, carry on with the normal write. A gate
    failure is a terminal ``failed`` outcome naming the owner, so the
    owner queue sees the real cause.

    A human suppression on the stub trumps the recovered DOI
    (:func:`_doi_human_suppressed`): the cleared scheme or dropped pair
    is an identifier a person removed, so folding the stub into that
    DOI's owner would retire it on the rejected identity — worse,
    ``merge_duplicate``'s marker unions would carry the mark onto the
    owner (``_merge_cleared_markers`` deletes the owner's matching DOI
    row outright). The stub stays live, keeps its title-fix todo, and is
    stamped terminal like any gate failure.
    """
    from precis.ingest.dedup import merge_duplicate
    from precis.utils.title_merge import title_merge_refusal

    doi = getattr(res, "doi", None)
    if not doi:
        return None
    from precis.identity import doi_twins

    owner_id = store.find_ref_by_identifier("doi", str(doi), kind="paper")
    if owner_id is None or owner_id == ref.id:
        owner_id = None
        for twin in doi_twins(str(doi)):
            owner_id = store.find_ref_by_identifier("doi", twin, kind="paper")
            if owner_id is not None:
                break
    if owner_id is None or owner_id == ref.id:
        return None
    owner = store.fetch_refs_by_ids([owner_id]).get(owner_id)
    if owner is None:
        return None
    handle = f"pa{owner_id}"

    def _suppressed() -> TitleRepairOutcome:
        if not dry_run:
            _stamp_title_repair_failed(
                store, ref.id, reasons=[f"doi-human-suppressed:{handle}"]
            )
        return TitleRepairOutcome(
            ref.id, "failed", detail=f"terminal:doi-human-suppressed:{handle}"
        )

    with store.pool.connection() as conn:
        suppressed = _doi_human_suppressed(conn, ref.id, str(doi))
    if suppressed:
        return _suppressed()
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT similarity(%s, %s)", (res.title or "", owner.title or "")
        ).fetchone()
    sim = float(row[0]) if row is not None and row[0] is not None else 0.0
    refusal = title_merge_refusal(
        res.title,
        res.year if res.year is not None else ref.year,
        res.author_dicts or ref.authors,
        owner.title,
        owner.year,
        owner.authors,
        sim=sim,
        unknown_year_min_sim=_DOI_OWNER_MERGE_UNKNOWN_YEAR_SIM,
    )
    if sim < _DOI_OWNER_MERGE_SIM or refusal is not None:
        if not dry_run:
            _stamp_title_repair_failed(store, ref.id, reasons=[f"doi-held-by-{handle}"])
        return TitleRepairOutcome(
            ref.id,
            "failed",
            detail=f"terminal:doi-held-by-{handle}:{refusal or 'low-similarity'}",
        )
    suppressed = False
    if not dry_run:
        with store.tx() as conn:
            # Both rows are locked in ascending id order — the order
            # merge_duplicate uses — before the suppression recheck, so
            # this never inverts against a concurrent merge. The recheck
            # then runs under the stub's lock: a clear landing between
            # the read above and this fold must still stop it
            # (check-then-act, like apply_resolution's cleared-scheme
            # guard).
            conn.execute(
                "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) "
                "ORDER BY ref_id FOR NO KEY UPDATE",
                ([owner_id, ref.id],),
            )
            if _doi_human_suppressed(conn, ref.id, str(doi)):
                suppressed = True
            else:
                merge_duplicate(
                    store,
                    survivor_ref_id=owner_id,
                    duplicate_ref_id=ref.id,
                    source=TITLE_FIX_SOURCE,
                    reason=f"title-repair: DOI {doi} already held by {handle}",
                    conn=conn,
                )
                _close_title_fix_todos(
                    store, ref.id, conn=conn, how="merged", new_title=owner.title or ""
                )
    if suppressed:
        return _suppressed()
    return TitleRepairOutcome(
        ref.id, "merged", detail=f"into {handle}", new_title=owner.title or ""
    )


def _repair_title_candidates(store: Store, ref: Any, stored_title: str) -> list[str]:
    """Title-search queries for a junk-titled ref: the stripped export name
    first, then the usual first-page body-chunk lines."""
    from precis.ingest.metadata_resolve import _title_candidates

    chunk_cands, _trusted = _title_candidates(store, ref)
    query = export_name_query(stored_title)
    cands = ([query] if query else []) + [
        c for c in chunk_cands if c.casefold() != query.casefold()
    ]
    return cands[:4]


def _resolve_openalex(
    store: Store,
    ref: Any,
    doi: str,
    *,
    openalex_fn: Any,
    email: str,
    call_timeout: float,
) -> Any:
    """OpenAlex work-by-DOI as a fallback when Crossref missed/declined.

    Fill-blanks-only for authors and year (``apply_resolution`` writes
    whatever the Resolution carries — an existing byline/year must not be
    clobbered by a lower-trust source). The title is stored raw and
    junk-checked on its plain view like any registry hit, then passes the
    same zero-overlap guard as the Crossref leg.
    """
    from precis.ingest.metadata_resolve import (
        _TIMED_OUT,
        Resolution,
        _bounded,
        _guard_registry_mismatch,
    )
    from precis.ingest.openalex_meta import normalize

    rid = ref.id
    work = _bounded(openalex_fn, doi, email, timeout=call_timeout)
    if work is _TIMED_OUT:
        return Resolution(rid, "miss", "doi", "openalex-timeout")
    if not isinstance(work, dict):
        return Resolution(rid, "miss", "doi", "openalex-miss")

    title = str(work.get("title") or work.get("display_name") or "").strip()
    if not title or is_garbage_title(title) or is_pii(title):
        return Resolution(rid, "discard", "doi", "openalex-title-junk")
    year = work.get("publication_year")
    res = Resolution(
        rid,
        "auto",
        "doi",
        "openalex-resolved",
        title=title,
        author_dicts=[] if ref.authors else normalize(work).byline_authors,
        year=int(year) if ref.year is None and isinstance(year, int) else None,
        doi=doi,
    )
    return _guard_registry_mismatch(store, res)


def _opening_chunks(store: Store, ref_id: int) -> tuple[list[Any], int]:
    from precis.ingest.article_spread import article_start_ord, foreign_tail_ord

    chunks = store.chunks.list_chunks_for_ref(ref_id)
    return chunks, article_start_ord(store, ref_id) or foreign_tail_ord(chunks) or 0


def _front_matter_title(
    store: Store, ref: Any, *, opening: tuple[list[Any], int] | None = None
) -> str | None:
    """The title the paper's own body already states, when its opening is
    unambiguous — the last leg of the junk-title cascade (gr658887).

    The signature is :func:`~precis.ingest.article_spread.front_matter_title`
    measured from the established boundary: the stamped
    ``article_start_ord``, else the structural
    :func:`~precis.ingest.article_spread.foreign_tail_ord` derivation —
    the same fallback the splice detector uses when a junk title and no
    DOI leave ``leading_foreign_ord`` without an anchor. A foreign
    leading tail can therefore never supply the title, and a body that
    still reads as a scanned-issue splice (``detect_issue_splice`` — the
    unflagged window before :func:`flag_spliced_issue_papers` runs in the
    same reconcile pass) is declined outright: no single title exists to
    persist. The derived string also has to clear the usual title-line
    gate (``_is_title_like`` — junk, PII, furniture and affiliation
    filters) before it may write.
    """
    from precis.ingest.article_spread import (
        detect_issue_splice,
        front_matter_title,
    )
    from precis.ingest.metadata_resolve import _is_title_like

    chunks, start = opening if opening is not None else _opening_chunks(store, ref.id)
    if detect_issue_splice(chunks, start_ord=start) is not None:
        return None
    title = front_matter_title(chunks, start_ord=start, scan_ords=6)
    return title if title and _is_title_like(title) else None


def repair_junk_title_papers(
    store: Store,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    grace_days: int = _TITLE_FIX_GRACE_DAYS,
    mailto: str = "",
    email: str = "",
    s2_api_key: str = "",
    call_timeout: float = 20.0,
    crossref_fn: Any = None,
    openalex_fn: Any = None,
    s2_fn: Any = None,
) -> list[TitleRepairOutcome]:
    """Repair junk-titled papers in place before the owner queue sees them.

    Companion to :func:`raise_junk_title_papers` (gr500372): that pass used
    to file a ``waiting-for:`` todo for every junk title, but most of the
    backlog was recoverable — export-name titles still have a DOI or a
    first page to resolve against. Before the cascade, the opening chunks
    are read for explicit publisher labels (:func:`publisher_title_notice`
    — the "Supporting information to <doi>" / "To cite this article"
    lines): a supplement label is a terminal verdict on its own, the
    record is an SI PDF rather than an article, so it terminal-stamps
    ``supplement-to:<doi>`` and returns before any registry leg. The
    cascade per paper, cheapest first:

    * **crossref** — stored DOI → Crossref (``_resolve_by_doi`` — edition +
      zero-overlap guards included).
    * **openalex** — same DOI at OpenAlex, on a Crossref miss.
    * **publisher-citation** — DOI-less papers only, between the DOI legs
      and the title leg: a "To cite this article" label names one DOI, so
      ``notice.doi`` is resolved at Crossref and the registry title is
      applied when it overlaps the label's text. The label alone never
      vouches — a bare DOI on a cover can still name a different work.
    * **title** — S2 title search (``_resolve_by_title``) over the stripped
      export name plus first-page body-chunk candidates, under the usual
      similarity/year/formula gates.
    * **front-matter** — last resort, no registry at all (gr658887): the
      paper's own opening chunk states the title unambiguously (a title
      head followed by a multi-name byline at the article boundary), so
      it is persisted rather than stamped as a failure for the owner
      queue.

    A resolved DOI that another live paper already holds means the stub is
    an undetected duplicate: the pass folds it into that owner
    (``merge_duplicate``, action ``merged``) under the ``merge_into``
    title gate rather than colliding on the DOI write (gr658635). A
    stub carrying a human DOI suppression (``meta.cleared_identifiers``
    / ``meta.dropped_identifiers`` — gr515246/gr517591) is never folded:
    the recovered DOI is an identifier a person removed, so the stub
    stays live and terminal-stamped for the owner queue instead.

    When no leg vouches for the paper, ``_apply_front_matter`` still reads
    the chunk-0 byline/date back into ``year``/``authors`` (gr658886) —
    the title stays junk for the owner queue, but the metadata stops
    being wrong. The same read reaches papers the cascade already
    repaired through :func:`repair_front_matter_metadata`, which the
    ``paper_reconcile`` pass runs right after this one.

    A successful leg also clears the paper's title-fix review — its row
    in the rolling batch todo plus any legacy per-paper todos
    (:func:`_close_title_fix_todos`) — the repair is exactly what they
    asked for. Terminal outcomes —
    miss and parked alike — stamp ``meta.title_repair_v`` so tomorrow's
    pass doesn't re-attempt (a parked ref already sits in the mismatch
    review queue; re-hitting it daily just re-burns the same lookups);
    transient misses (timeouts) stay unstamped. ``RateLimited`` defers the
    rest of the batch unstamped, like ``paper_meta_enrich``. The stamp is
    also what lets :func:`raise_junk_title_papers` file a todo — so the
    owner queue only ever holds papers the cascade actually concluded on
    (gr508499). Papers already flagged as spliced scanned issues
    (``ingest:spread`` / ``issue_splice``, gr658690) are excluded: no
    single title exists to resolve, a lucky registry hit would only
    disguise the splice, and the split ask routes them instead.

    One paper class never reaches the registry legs (gr658650): a body
    whose chunk-keyword topics diverge sharply partway through — the OCR
    bleed-through concatenation of 2-4 unrelated scanned articles — has
    no one honest title, so the cascade diverts it *before* the first
    lookup, stamps ``title_repair_v`` like any terminal outcome, and the
    raise leg routes it to a body-split todo instead of a title-fix
    one. The diversion reuses :func:`classify_body_split` over the
    ``chunks.keywords`` the ``view='toc'`` cluster breakdown segments
    by; a keyword-barren body is unjudgeable and falls through to the
    normal legs. A sharp boundary that is the paper's own Supporting
    Information restarting (repeated opening title/byline, SI furniture
    past the break) is no concatenation — the paper keeps the registry
    legs (:func:`_si_restart_at_boundary`, gr813485).

    Returns one :class:`TitleRepairOutcome` per candidate; ``dry_run``
    (default) resolves but writes nothing.
    """
    from precis.ingest.add import ARTICLE_SPREAD_SOURCE
    from precis.ingest.article_spread import ISSUE_SPLICE_EVENT
    from precis.ingest.crossref import lookup_crossref
    from precis.ingest.openalex_meta import fetch_openalex_work
    from precis.ingest.semantic_scholar import S2RateLimited, lookup_s2
    from precis.utils.rate_limit import RateLimited

    if crossref_fn is None:
        crossref_fn = lambda doi, m: lookup_crossref(doi, mailto=m)  # noqa: E731
    if openalex_fn is None:
        openalex_fn = lambda doi, e: fetch_openalex_work(doi, email=e)  # noqa: E731
    if s2_fn is None:
        s2_fn = lambda title, key: lookup_s2(title, api_key=key)  # noqa: E731

    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.title,
                   coalesce(r.meta->>'entry_type', '') AS entry_type,
                   (SELECT min(d.id_value) FROM ref_identifiers d
                     WHERE d.ref_id = r.ref_id AND d.id_kind = 'doi') AS doi,
                   COALESCE((SELECT ck.id_value FROM ref_identifiers ck
                              WHERE ck.ref_id = r.ref_id
                                AND ck.id_kind = 'cite_key'
                              ORDER BY ck.created_at, ck.id_value LIMIT 1), '') AS cite_key
              FROM refs r
             WHERE r.kind = 'paper'
               AND r.retired_at IS NULL
               AND r.human_verified_at IS NULL
               AND r.created_at < now() - make_interval(days => %s)
               AND NOT EXISTS (
                     SELECT 1 FROM ref_events e
                      WHERE e.ref_id = r.ref_id
                        AND e.source = %s AND e.event = %s)
               AND coalesce(CASE
                     WHEN jsonb_typeof(r.meta->'title_repair_v') = 'number'
                     THEN (r.meta->>'title_repair_v')::int END, 0)
                   < %s
             ORDER BY r.ref_id
            """,
            (
                grace_days,
                ARTICLE_SPREAD_SOURCE,
                ISSUE_SPLICE_EVENT,
                _TITLE_REPAIR_VERSION,
            ),
        ).fetchall()

    candidates = [
        (int(r[0]), (r[1] or "").strip(), r[3], r[4] or "")
        for r in rows
        # Non-article entry_types keep their (often section-shaped)
        # titles — the junk rules are article-title rules (gr515227).
        if not r[2] or str(r[2]).strip().lower() in _ARTICLE_ENTRY_TYPES
    ]
    ref_map = store.fetch_refs_by_ids([c[0] for c in candidates])

    outcomes: list[TitleRepairOutcome] = []
    seen = 0
    enrich_owned = 0
    deferred = False
    for ref_id, stored_title, doi, cite_key in candidates:
        placeholder = is_placeholder_title(stored_title)
        junk = is_pii(stored_title) or is_garbage_title(stored_title)
        if not (placeholder or junk):
            continue  # real titles skip
        if placeholder and doi:
            enrich_owned += 1  # enrich owns DOI'd placeholders
            continue
        ref = ref_map.get(ref_id)
        if ref is None:
            continue
        if limit and seen >= limit:
            break
        seen += 1
        # gr658650: an OCR-concatenated multi-article body has no one
        # honest title — resolving one would paste an article's name over
        # a foreign body. Divert before the first registry lookup; the
        # stamp is what lets the raise leg route the paper to a
        # body-split todo instead of a title-fix one.
        split = _body_split_verdict(store, ref_id)
        if split is not None:
            if not dry_run:
                _stamp_title_repair_failed(store, ref_id, reasons=["body-split"])
            outcomes.append(TitleRepairOutcome(ref_id, "split", detail=split.line()))
            continue
        try:
            outcomes.append(
                _repair_one(
                    store,
                    ref,
                    stored_title,
                    doi,
                    mailto=mailto,
                    email=email,
                    s2_api_key=s2_api_key,
                    call_timeout=call_timeout,
                    crossref_fn=crossref_fn,
                    openalex_fn=openalex_fn,
                    s2_fn=s2_fn,
                    dry_run=dry_run,
                )
            )
        except (RateLimited, S2RateLimited):
            deferred = True
            log.info(
                "repair_junk_title_papers: upstream refused at ref %d; "
                "deferring the rest unstamped",
                ref_id,
            )
            break
        except Exception:
            log.exception("repair_junk_title_papers: ref %d failed", ref_id)
            outcomes.append(TitleRepairOutcome(ref_id, "failed", detail="error"))
    # Always logged (gr508499): a silent pass is indistinguishable from a
    # leg that never ran — the summary is what proves the leg executed.
    log.info(
        "repair_junk_title_papers: attempted %d junk-title paper(s) "
        "(cap %s)%s; %d placeholder-with-DOI skipped to enrich",
        len(outcomes),
        limit if limit else "none",
        "; rest deferred after upstream refusal" if deferred else "",
        enrich_owned,
    )
    return outcomes


_PLACEHOLDER_AUTHOR_WORDS = frozenset({"user", "anonymous", "unknown", "admin"})


def _authors_are_placeholder(authors: Any) -> bool:
    """True when *authors* is blank or only ingest placeholders
    (``Nature User``, ``Anonymous``) — safe to overwrite from the byline."""
    names = author_names(authors or [])
    return all(
        not n.strip()
        or is_junk_author_name(n)
        or _PLACEHOLDER_AUTHOR_WORDS & {w.lower().strip(".,") for w in n.split()}
        for n in names
    )


def _apply_front_matter(store: Store, ref: Any, *, dry_run: bool) -> str:
    """Fix a wrong ``year`` and blank/placeholder ``authors`` from the
    paper's chunk-0 front matter (gr658886). Real stored authors are never
    overwritten; the year is, since ingest defaults it to the ingestion
    year — but only on explicit publication-date evidence (a month-year
    anchored on the cover, per :func:`parse_front_matter`'s rules, never
    an editorial ``received``/``revised`` line or a date in body text).

    Stamps ``meta.front_matter_v`` either way so
    :func:`repair_front_matter_metadata` never re-reads a chunk 0 the
    parser already settled at this version. Returns a short detail
    string ("" when nothing changed)."""
    from precis.ingest.front_matter import parse_front_matter
    from precis.ingest.metadata_resolve import _chunk0_text

    fm = parse_front_matter(_chunk0_text(store, ref.id), ref.title)
    year = fm.year if fm.year and fm.year != ref.year else None
    authors = (
        fm.authors if fm.authors and _authors_are_placeholder(ref.authors) else None
    )
    if year is None and authors is None:
        if not dry_run:
            with store.tx() as conn:
                store.update_paper_fields(
                    ref.id,
                    meta_patch={"front_matter_v": _FRONT_MATTER_VERSION},
                    source=TITLE_FIX_SOURCE,
                    conn=conn,
                )
        return ""
    if not dry_run:
        with store.tx() as conn:
            store.update_paper_fields(
                ref.id,
                year=year,
                authors=authors,
                meta_patch={"front_matter_v": _FRONT_MATTER_VERSION},
                source=TITLE_FIX_SOURCE,
                conn=conn,
            )
    return "front-matter:" + ",".join(
        k for k, v in (("year", year), ("authors", authors)) if v
    )


def _repair_one(
    store: Store,
    ref: Any,
    stored_title: str,
    doi: str | None,
    *,
    mailto: str,
    email: str,
    s2_api_key: str,
    call_timeout: float,
    crossref_fn: Any,
    openalex_fn: Any,
    s2_fn: Any,
    dry_run: bool,
) -> TitleRepairOutcome:
    """Run the repair cascade for one junk-titled paper (see
    :func:`repair_junk_title_papers` for the leg order and stamping rule)."""
    from precis.ingest.article_spread import mark_article_start
    from precis.ingest.metadata_resolve import (
        Resolution,
        _resolve_by_doi,
        _resolve_by_title,
        apply_resolution,
        park_mismatch,
    )

    rid = ref.id

    # gr515439: when the leading body chunks are the previous article's
    # tail, stamp ``meta.article_start_ord`` first so every reader below
    # (title candidates, chunk-0 overlap, edition check) looks at the
    # paper's own front matter, not the foreign text that produced the
    # junk title. Best-effort: no confident boundary = no mark.
    if not dry_run:
        mark_article_start(store, rid)

    def _applied(how: str, title: str) -> TitleRepairOutcome:
        return TitleRepairOutcome(rid, how, new_title=title)

    def _apply_resolution(res: Any, how: str) -> TitleRepairOutcome:
        if not dry_run:
            apply_resolution(store, res, source=TITLE_FIX_SOURCE)
            with store.tx() as conn:
                _close_title_fix_todos(
                    store, rid, conn=conn, how=how, new_title=res.title
                )
                store.append_event(
                    rid,
                    source=TITLE_FIX_SOURCE,
                    event="title_repaired",
                    payload={"how": how, "title": res.title[:200]},
                    conn=conn,
                )
        return _applied(how, res.title)

    reasons: list[str] = []

    def _verdict_outcome(res: Any, how: str) -> TitleRepairOutcome | None:
        """Outcome for a terminal verdict, else ``None`` to keep cascading."""
        reasons.append(res.reason)
        if res.verdict == "auto":
            return _apply_resolution(res, how)
        if res.verdict == "review" and str(res.reason).startswith(
            "recovered-doi-owned-by-"
        ):
            # The title leg found a DOI a live paper holds: a duplicate,
            # not a metadata fix (gr658635).
            return _merge_into_doi_owner(store, ref, res, dry_run=dry_run)
        if res.verdict == "parked":
            if not dry_run:
                park_mismatch(store, res, source=TITLE_FIX_SOURCE)
                # Parked is terminal at this cascade version — the conflict
                # waits on a human, and the data won't differ tomorrow.
                # Stamp it (gr508499): unstamped, the same paper re-burned
                # a registry lookup every daily pass forever.
                _stamp_title_repair_failed(store, rid, reasons=[res.reason])
            return TitleRepairOutcome(rid, "parked", detail=res.reason)
        return None

    from precis.ingest.article_spread import publisher_title_notice

    opening = _opening_chunks(store, rid)
    chunks, start = opening
    # Pre-cascade notice check: a supplement label ("Supporting
    # information to <doi>") means this record is an SI PDF, not an
    # article — terminal-stamp it before any registry leg.
    notice = publisher_title_notice(chunks, start_ord=start)
    if notice and notice.kind == "supplement":
        reason = f"supplement-to:{notice.doi}"
        if not dry_run:
            _stamp_title_repair_failed(store, rid, reasons=[reason])
        return TitleRepairOutcome(rid, "failed", detail=f"terminal:{reason}")

    # Leg 1 — stored DOI at Crossref, then OpenAlex on a miss.
    if doi:
        out = _verdict_outcome(
            _resolve_by_doi(
                store,
                ref,
                doi,
                mailto=mailto,
                crossref_fn=crossref_fn,
                call_timeout=call_timeout,
            ),
            "crossref",
        )
        if out is not None:
            return out
        out = _verdict_outcome(
            _resolve_openalex(
                store,
                ref,
                doi,
                openalex_fn=openalex_fn,
                email=email,
                call_timeout=call_timeout,
            ),
            "openalex",
        )
        if out is not None:
            return out

    # Publisher-citation leg (DOI-less papers only) — a "To cite this
    # article" label names one DOI; resolve it and let it vouch only
    # when the registry title overlaps the label's text.
    if not doi and notice and notice.kind == "citation":
        from precis.ingest.verify_metadata import content_tokens, title_overlap

        citation = _resolve_by_doi(
            store,
            ref,
            notice.doi,
            mailto=mailto,
            crossref_fn=crossref_fn,
            call_timeout=call_timeout,
        )
        reasons.append(citation.reason)
        # The citation is independent evidence only when it prints the
        # title too. A bare DOI on a cover can still name a different work.
        if citation.verdict == "auto" and title_overlap(
            citation.title, notice.text
        ) >= max(3, len(content_tokens(citation.title))):
            return _apply_resolution(
                Resolution(
                    rid, "auto", "-", "publisher-citation", title=citation.title
                ),
                "front-matter",
            )

    # Leg 2 — title search over the stripped export name + first-page lines.
    out = _verdict_outcome(
        _resolve_by_title(
            store,
            ref,
            candidates=_repair_title_candidates(store, ref, stored_title),
            trusted_title=False,
            s2_fn=s2_fn,
            s2_api_key=s2_api_key,
            call_timeout=call_timeout,
        ),
        "title",
    )
    if out is not None:
        return out

    # Leg 3 — the paper's own front matter (gr658887): every registry
    # leg missed, but the body's opening chunk may still state the title
    # unambiguously — a title head immediately followed by a multi-name
    # byline, the article-opening signature the spread detectors test.
    # That derived title is what the display fallback already renders;
    # persist it instead of stamping a failure the owner queue then
    # fixes by hand. Parked conflicts never reach here — they return
    # above, so a local write can't mask a registry mismatch.
    derived = _front_matter_title(store, ref, opening=opening)
    if derived:
        return _apply_resolution(
            Resolution(rid, "auto", "-", "front-matter", title=derived),
            "front-matter",
        )

    # No registry vouched for it — the chunk-0 byline and date still state
    # the year and authors the title was read from (gr658886).
    fm_detail = _apply_front_matter(store, ref, dry_run=dry_run)

    transient = any(r in _TRANSIENT_MISS_REASONS for r in reasons)
    if not transient and not dry_run:
        _stamp_title_repair_failed(store, rid, reasons=reasons)
    if fm_detail:
        reasons.append(fm_detail)
    return TitleRepairOutcome(
        rid,
        "failed",
        detail=("transient:" if transient else "terminal:")
        + (";".join(r for r in reasons if r) or "no-resolution"),
    )


def repair_front_matter_metadata(
    store: Store,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    grace_days: int = _TITLE_FIX_GRACE_DAYS,
) -> list[TitleRepairOutcome]:
    """Backfill ``year``/``authors`` on papers the title-fix pipeline
    already touched, from the same chunk-0 front matter the title came
    off (gr658886).

    The cascade repaired a batch of titles off chunk-0 cover pages but
    left whatever ``year``/``authors`` ingest had guessed — the
    ingestion year (1981–1987 tech reports stamped 2009) and a blank or
    placeholder byline (``Nature User``) — because nothing read the
    byline/date sitting beside the title. Those papers no longer have
    junk titles, so :func:`repair_junk_title_papers` never selects them;
    this sweep reaches them by provenance instead: a ref that carries a
    title-fix event (``title_repaired``, or ``title_repair_failed`` — a
    stamped failure's year and byline are just as wrong even while its
    title still waits on a human) or a title-fix todo. Selecting on
    events, not on ``title_repair_v``, is deliberate: it reaches the
    stamped-failure backlog without bumping
    :data:`_TITLE_REPAIR_VERSION`, which would re-burn the registry
    lookups that stamp exists to prevent.

    Idempotent: each selected paper is stamped ``meta.front_matter_v``
    at :data:`_FRONT_MATTER_VERSION` once parsed, whether or not the
    front matter yielded anything — a deterministic re-parse returns the
    same nothing, so the stamp is what keeps the daily pass cheap.
    SQL-only: no network, no Marker. Overwrite rules are
    :func:`_apply_front_matter`'s: a real stored byline is never
    touched, and the year moves only on explicit publication-date
    evidence.

    Returns one :class:`TitleRepairOutcome` per paper the parse changed
    something on (``action='front-matter'``) or that raised; a paper
    with nothing to fix is stamped silently.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id,
                   coalesce(r.meta->>'entry_type', '') AS entry_type
              FROM refs r
             WHERE r.kind = 'paper'
               AND r.retired_at IS NULL
               AND r.human_verified_at IS NULL
               AND r.created_at < now() - make_interval(days => %s)
               AND coalesce(CASE
                     WHEN jsonb_typeof(r.meta->'front_matter_v') = 'number'
                     THEN (r.meta->>'front_matter_v')::int END, 0)
                   < %s
               AND (EXISTS (SELECT 1 FROM ref_events e
                             WHERE e.ref_id = r.ref_id
                               AND e.source = %s
                               AND e.event IN ('title_repaired',
                                               'title_repair_failed'))
                    OR EXISTS (SELECT 1 FROM refs t
                                WHERE t.kind = 'todo'
                                  AND t.meta->>'source' = %s
                                  AND t.meta->>'paper_ref_id'
                                      = r.ref_id::text))
             ORDER BY r.ref_id
            """,
            (
                grace_days,
                _FRONT_MATTER_VERSION,
                TITLE_FIX_SOURCE,
                TITLE_FIX_SOURCE,
            ),
        ).fetchall()
    ref_ids = [
        int(r[0])
        for r in rows
        # Same document-type gate as the repair cascade (gr515227).
        if not r[1] or str(r[1]).strip().lower() in _ARTICLE_ENTRY_TYPES
    ]
    if limit:
        ref_ids = ref_ids[:limit]

    ref_map = store.fetch_refs_by_ids(ref_ids)
    outcomes: list[TitleRepairOutcome] = []
    clean = 0
    for rid in ref_ids:
        ref = ref_map.get(rid)
        if ref is None:
            continue
        try:
            detail = _apply_front_matter(store, ref, dry_run=dry_run)
        except Exception:
            log.exception("repair_front_matter_metadata: ref %d failed", rid)
            outcomes.append(TitleRepairOutcome(rid, "failed", detail="error"))
            continue
        if detail:
            outcomes.append(TitleRepairOutcome(rid, "front-matter", detail=detail))
        else:
            clean += 1
    # Always logged, like the repair leg's summary: a silent sweep is
    # indistinguishable from one that never ran.
    log.info(
        "repair_front_matter_metadata: swept %d title-touched paper(s); "
        "%d updated, %d already clean",
        len(ref_ids),
        sum(1 for o in outcomes if o.action == "front-matter"),
        clean,
    )
    return outcomes


def raise_junk_title_papers(
    store: Store,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    grace_days: int = _TITLE_FIX_GRACE_DAYS,
) -> list[int]:
    """Queue terminal junk-title failures in the rolling paper-title review.

    A paper whose stored title is junk (``"__"``, a filename, PII, blank,
    or the no-title sentinel) still resolves in citations, so an untitled
    paper silently stands in for a real one (gr477964). Eligibility
    deliberately mirrors the repair leg's skip set (gr508499): only papers
    the :func:`repair_junk_title_papers` cascade has *concluded* on —
    ``meta.title_repair_v`` stamped at the current
    ``_TITLE_REPAIR_VERSION`` — get a todo. Filing on papers the cascade
    hadn't reached yet made the todo's "automation could not repair it"
    claim false and let this leg outrun repair: both legs cap at the same
    per-pass rate but selected independently, so the queue grew at filing
    rate (10/day every day) while repair worked its own backlog. With the
    stamp gate the queue grows only at the true terminal-failure rate.
    Automation that *can* still fix a paper (a placeholder with a DOI is
    re-armed by :func:`requeue_placeholder_title_papers`; the cascade
    retries transient misses unstamped) is left alone; the rest is raised
    in one clerical batch, keyed by paper ref so cite-key aliases
    cannot duplicate review rows.

    One routed variant (gr658650): before a title-fix todo is filed, the
    paper's body is checked for the OCR-concatenation signature — chunk
    keywords that diverge sharply partway through (:func:`classify_body_split`,
    the same ``chunks.keywords`` signal the ``view='toc'`` cluster breakdown
    shows). A concatenated body has no one honest title, so the paper is
    tagged :data:`BODY_SPLIT_TAG`, the split is journalled, and the todo
    asks for the missing body-partition op (see :data:`BODY_SPLIT_TAG`
    for why ``split_body`` / ``move_body_to`` cannot do it), tagged
    ``waiting-for:<login>`` + :data:`SPLIT_FIX_TAG` with
    ``meta.source`` = :data:`SPLIT_FIX_SOURCE`. The reroute closes only
    OPEN title-fix todos; closed non-done ones (won't-do / auto-timeout)
    are a human's verdict and stay untouched. A boundary that is the
    paper's own Supporting Information restarting — the opening
    title/byline repeated at the break, SI furniture past it — is not a
    concatenation and stays on the title-fix route
    (:func:`_si_restart_at_boundary`, gr813485).

    Skipped: retired papers; human-verified papers (a human already judged
    the title — repair never stamps them, so they could never leave this
    queue either); papers whose ``meta.entry_type`` is set to a NON-article
    type (dissertation, proceedings volume, component, other, … — those
    document types legitimately carry the section-shaped titles the junk
    rules flag; gr515227); placeholder-titled papers that carry a DOI
    (the enrich route owns them); papers younger than ``grace_days``;
    papers the repair cascade has not yet concluded on.

    Spliced issues route too (gr658690): a paper carrying an
    ``ingest:spread`` / ``issue_splice`` journal row is a whole scanned
    journal issue — several unrelated articles in one record — so no title
    assignment can ever satisfy its todo. The splice signature is its own
    terminal verdict, so the route skips every title-repair gate: no
    ``title_repair_v`` stamp is required (a transient-failure loop could
    never produce one), the junk-title predicates don't apply (a lucky
    repair can't un-splice the body), and a DOI'd placeholder isn't left
    to enrich (the DOI fixes at most one of the spliced articles). Those
    papers get the same :data:`SPLIT_FIX_TAG` / :data:`SPLIT_FIX_SOURCE`
    split todo, and any open title-fix todos for the same paper are
    auto-resolved (``how='issue_splice'``) so the queue never holds both
    asks at once.

    Idempotent: paper ref IDs identify rows in a batch and legacy todos.
    A paper with an open review of the kind this pass would file, or one
    closed with any status other than ``STATUS:done`` (``wontfix``: a
    human chose to leave it), is never re-filed. When every prior todo is
    ``STATUS:done`` and the title is still junk, the fix did not take, so
    the paper is appended as a row to the rolling batch todo
    (:data:`TITLE_REVIEW`), which holds until the batch itself is closed.
    Returns the paper ref_ids a batch row was (or, dry-run, would be)
    filed for.
    """
    from precis.config import load_config
    from precis.ingest.add import ARTICLE_SPREAD_SOURCE
    from precis.ingest.article_spread import ISSUE_SPLICE_EVENT
    from precis.utils.handle_registry import format_handle

    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.title, r.owner_login,
                   coalesce(r.meta->>'entry_type', '') AS entry_type,
                   COALESCE((SELECT ck.id_value FROM ref_identifiers ck
                              WHERE ck.ref_id = r.ref_id
                                AND ck.id_kind = 'cite_key'
                              ORDER BY ck.created_at, ck.id_value LIMIT 1), ''),
                   EXISTS (SELECT 1 FROM ref_identifiers d
                            WHERE d.ref_id = r.ref_id AND d.id_kind = 'doi'),
                   EXISTS (SELECT 1 FROM ref_events e
                            WHERE e.ref_id = r.ref_id
                              AND e.source = %s AND e.event = %s) AS spliced,
                   EXISTS (SELECT 1 FROM refs t
                            WHERE t.kind = 'todo' AND t.retired_at IS NULL
                              AND ((t.meta->>'source' = %s
                                    AND t.meta->>'paper_ref_id' = r.ref_id::text)
                                OR (t.meta->>'source' = %s
                                    AND (t.meta->'review_rows') ? r.ref_id::text))
                              AND NOT EXISTS (
                                    SELECT 1 FROM ref_tags rt
                                      JOIN tags tg USING (tag_id)
                                     WHERE rt.ref_id = t.ref_id
                                       AND tg.namespace = 'STATUS'
                                       AND tg.value = 'done')) AS has_open_title_todo,
                   EXISTS (SELECT 1 FROM refs t
                            WHERE t.kind = 'todo'
                              AND t.meta->>'source' = %s
                              AND t.meta->>'paper_ref_id' = r.ref_id::text
                              AND NOT EXISTS (
                                    SELECT 1 FROM ref_tags rt
                                      JOIN tags tg USING (tag_id)
                                     WHERE rt.ref_id = t.ref_id
                                       AND tg.namespace = 'STATUS'
                                       AND tg.value = 'done')) AS has_open_split_todo
              FROM refs r
             WHERE r.kind = 'paper'
               AND r.retired_at IS NULL
               AND r.human_verified_at IS NULL
               AND r.created_at < now() - make_interval(days => %s)
               AND (
                     EXISTS (SELECT 1 FROM ref_events e2
                              WHERE e2.ref_id = r.ref_id
                                AND e2.source = %s AND e2.event = %s)
                     OR coalesce(CASE
                           WHEN jsonb_typeof(r.meta->'title_repair_v') = 'number'
                           THEN (r.meta->>'title_repair_v')::int END, 0)
                         >= %s
                   )
             ORDER BY r.ref_id
            """,
            (
                ARTICLE_SPREAD_SOURCE,
                ISSUE_SPLICE_EVENT,
                TITLE_FIX_SOURCE,
                TITLE_REVIEW.batch_source,
                SPLIT_FIX_SOURCE,
                grace_days,
                ARTICLE_SPREAD_SOURCE,
                ISSUE_SPLICE_EVENT,
                _TITLE_REPAIR_VERSION,
            ),
        ).fetchall()

    todo: list[
        tuple[int, str, str | None, str, str, bool, BodySplitVerdict | None]
    ] = []
    for (
        ref_id,
        title,
        owner,
        entry_type,
        cite_key,
        has_doi,
        spliced,
        has_open_title_todo,
        has_open_split_todo,
    ) in rows:
        t = (title or "").strip()
        if spliced:
            # A confirmed splice files the split ask on the signature
            # alone — the entry_type / junk-title / DOI-placeholder gates
            # below are all title-repair gates and don't apply (gr658690).
            if has_open_split_todo:
                continue
            todo.append(
                (
                    int(ref_id),
                    t,
                    owner,
                    cite_key,
                    "spliced",
                    bool(has_open_title_todo),
                    None,
                )
            )
            continue
        # Non-article entry_types keep their (often section-shaped)
        # titles — the junk rules are article-title rules (gr515227).
        if entry_type and entry_type.strip().lower() not in _ARTICLE_ENTRY_TYPES:
            continue
        if is_placeholder_title(t):
            if has_doi:
                continue  # paper_meta_enrich / requeue_placeholder_title_papers
        elif not (is_pii(t) or is_garbage_title(t)):
            continue
        # gr658650: an OCR-concatenated multi-article body has no one
        # honest title — divert to the split ask BEFORE the plain
        # title-fix re-file guard below; an open title-fix todo filed
        # before the signal was seen is closed at write time.
        verdict = _body_split_verdict(store, int(ref_id))
        if verdict is not None:
            if has_open_split_todo:
                continue
            todo.append(
                (
                    int(ref_id),
                    t,
                    owner,
                    cite_key,
                    "split",
                    bool(has_open_title_todo),
                    verdict,
                )
            )
            continue
        if has_open_title_todo:
            continue
        todo.append((int(ref_id), t, owner, cite_key, "title", False, None))
    if limit:
        todo = todo[:limit]
    if dry_run:
        return [t[0] for t in todo]

    title_rows = {
        str(ref_id): title_row(ref_id, cite_key, t)
        for ref_id, t, _, cite_key, kind, _, _ in todo
        if kind == "title"
    }
    if title_rows:
        with store.tx() as conn:
            TITLE_REVIEW.add(store, title_rows, conn=conn)
    default_owner = load_config().owner
    for ref_id, t, owner, cite_key, kind, had_title_todo, verdict in todo:
        if kind == "title":
            continue
        login = owner or default_owner
        handle = f"paper:{format_handle('paper', ref_id)}"
        if kind == "spliced":
            source = SPLIT_FIX_SOURCE
            text = (
                f"Split {handle} (cite_key {cite_key or '?'}): the stored "
                "body is a scanned journal issue splicing several "
                "unrelated articles into one record — no single title can "
                f"describe it (stored title {t!r}). Split the body into "
                "one paper record per article."
            )
            fix_tag = SPLIT_FIX_TAG
        else:
            assert verdict is not None
            source = SPLIT_FIX_SOURCE
            text = (
                f"Split body of {handle} (cite_key {cite_key or '?'}): stored "
                f"title {t!r} is junk and the body reads as 2+ unrelated "
                f"articles concatenated by a scanned-issue ingest (near-zero "
                f"keyword overlap across ord {verdict.boundary_ord}: "
                f"{verdict.left_chunks} + {verdict.right_chunks} chunks). "
                "No single honest title exists — do NOT assign one, and do "
                "NOT run split_body / move_body_to here: those doors move "
                "the WHOLE body to one ref (precis-paper-ref-help), so "
                "they cannot partition this record and would strand the "
                "other article(s). The needed repair is a body-partition "
                "op cutting at the flagged boundary into one ref per "
                "article — it does not exist yet; file a gripe for it "
                "(precis-gripe-help) and leave this record untitled and "
                "flagged body:needs_split."
            )
            fix_tag = SPLIT_FIX_TAG
        with store.tx() as conn:
            if kind == "split":
                assert verdict is not None
                # Reroute: an OPEN title-fix todo filed before the split
                # signal was seen is superseded by the split todo
                # (gr658650). Closed non-done todos (a human's won't-do /
                # auto-timeout verdict) are left untouched —
                # _open_title_fix_todo_ids only returns still-open ones.
                if had_title_todo:
                    _close_title_fix_todos(
                        store, ref_id, conn=conn, how="body-split", new_title=""
                    )
                store.add_tag(
                    ref_id, Tag.open(BODY_SPLIT_TAG), set_by="system", conn=conn
                )
                store.append_event(
                    ref_id,
                    source=SPLIT_FIX_SOURCE,
                    event="flagged",
                    payload={
                        "boundary_ord": verdict.boundary_ord,
                        "left_chunks": verdict.left_chunks,
                        "right_chunks": verdict.right_chunks,
                        "jaccard": verdict.jaccard,
                    },
                    conn=conn,
                )
            todo_ref = store.insert_ref(
                kind="todo",
                slug=None,
                title=text,
                meta={"source": source, "paper_ref_id": ref_id},
                conn=conn,
            )
            if kind == "spliced" and had_title_todo:
                # gr658690: the old ask ("set a real title") is impossible
                # for a spliced issue — close it so the queue holds only the
                # split ask.
                _close_title_fix_todos(
                    store, ref_id, conn=conn, how="issue_splice", new_title=""
                )
            store.add_tag(
                todo_ref.id,
                Tag.closed("STATUS", "open"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
            for tag in (f"waiting-for:{login}", fix_tag):
                store.add_tag(
                    todo_ref.id, Tag.parse_strict(tag), set_by="system", conn=conn
                )
    if todo:
        log.info(
            "raise_junk_title_papers: queued %d paper(s) (%d split)",
            len(todo),
            sum(1 for t in todo if t[4] != "title"),
        )
    return [t[0] for t in todo]


def requeue_papers_for_enrich(
    store: Store, ref_ids: list[int] | None, *, dry_run: bool = True
) -> list[int]:
    """Re-arm ``paper_meta_enrich`` over the named papers (``precis enrich-rearm``).

    The enrich pass visits each paper once and stamps
    ``meta.authors_resolved_at``; a paper visited before the pass learned a
    new field (volume/number/pages, say) never gets it. This clears that
    stamp on the given ``ref_ids`` so the pass re-claims them on its next
    cycle. Nothing is fetched or written beyond the stamp and a
    ``paper_reconcile``/``enrich_rearmed`` breadcrumb.

    Pass `None` to select the all-caps title backfill cohort.

    Selected: live papers that carry a DOI (nothing for Crossref to resolve
    otherwise) and currently have the stamp (an unstamped one is claimable
    already). A re-visit is safe: the pass never overwrites
    human-verified authors or any meta field the ref already carries
    (fill-blanks-only).

    Returns the selected ref_ids, in the order given, de-duplicated; a dry
    run returns what it *would* act on without writing.
    """
    wanted = (
        list(dict.fromkeys(int(i) for i in ref_ids)) if ref_ids is not None else None
    )
    if wanted == []:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
             WHERE CASE WHEN %s::bigint[] IS NULL
                        THEN length(r.title) > 25 AND r.title = upper(r.title)
                        ELSE r.ref_id = ANY(%s::bigint[]) END
               AND r.kind = 'paper'
               AND r.retired_at IS NULL
               AND r.meta ? 'authors_resolved_at'
               AND EXISTS (
                     SELECT 1 FROM ref_identifiers ri
                      WHERE ri.ref_id = r.ref_id AND ri.id_kind = 'doi'
                   )
             ORDER BY r.ref_id
            """,
            (wanted, wanted),
        ).fetchall()
    eligible = {int(r[0]) for r in rows}
    selected = (
        sorted(eligible) if wanted is None else [i for i in wanted if i in eligible]
    )

    if not dry_run:
        for ref_id in selected:
            with store.tx() as conn:
                conn.execute(
                    "UPDATE refs SET meta = meta - 'authors_resolved_at' "
                    "WHERE ref_id = %s",
                    (ref_id,),
                )
                store.append_event(
                    ref_id,
                    source="paper_reconcile",
                    event="enrich_rearmed",
                    payload={"reason": "operator re-arm (enrich-rearm)"},
                    conn=conn,
                )
        log.info("requeue_papers_for_enrich: re-armed %d paper(s)", len(selected))
    return selected


__all__ = [
    "BODILESS_HEAL_SOURCE",
    "SPLIT_FIX_SOURCE",
    "SPLIT_FIX_TAG",
    "BodilessOutcome",
    "MetadataHygieneStats",
    "bodiless_extract_per_pass",
    "collapse_superseded_chains",
    "flag_spliced_issue_papers",
    "heal_bodiless_pdfs",
    "heal_bodiless_ref",
    "heal_drifted_cards",
    "is_filename_like_title",
    "metadata_hygiene_stats",
    "migrate_dangling_paper_links",
    "raise_junk_title_papers",
    "requeue_front_matter_only_papers",
    "requeue_papers_for_enrich",
    "requeue_placeholder_title_papers",
    "requeue_stranded_fetches",
]

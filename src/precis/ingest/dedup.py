"""Duplicate-paper reconciliation — merge a duplicate ref into a survivor.

Entry points share one merge primitive:

* **Phase 1** (in :mod:`precis.ingest.remediate`): when ``fix-metadata``
  re-derives a DOI that a *different* live ref already owns, the suspect
  is a duplicate of that canonical — :func:`merge_duplicate` folds it in
  rather than erroring.
* **Phase 2** (:func:`reconcile_by_pdf_sha256`): a standing sweep that
  collapses live paper refs sharing a ``pdf_sha256`` (the same file
  ingested as two refs) to the best survivor.
* **Phase 3** (:func:`reconcile_by_title_similarity`): the title sweep —
  folds a leaked *identifier-less* stub into the held paper its title
  names, leaving sub-confidence matches for review. Bounded per call
  (gr812717): each compared stub is stamped with the signature it was
  judged against — the held set plus its own match inputs — and the
  backlog runs least-recently-compared first, so a run does a slice,
  progress survives a held-set change, and an unchanged held set never
  re-triggers a compare.
* **Acquire-time** (:func:`fold_stub_into_held_twin`): the identifier-
  *bearing* twin of Phase 3 — a stub that carries an arXiv/DOI id (so
  both the sweep and the mint-time title guard skip it) folds at
  acquire time into the held paper that never recorded that id
  (gr784146).

The merge is the same shape as ``ingest/add._reconcile_orphan_stub``:
migrate external identifiers + graph edges to the survivor, record a
``supersedes`` edge + ``meta.superseded_by`` on the loser, soft-delete it
(reversible), and write audit ``ref_events`` on both. Never hard-deletes;
``probe_existing`` already filters soft-deleted refs, so a retired
duplicate can't resurrect.

Chunk handles get the record handle's courtesy too (gr690836): every
loser body chunk writes a ``chunk_supersede`` redirect — onto its
re-minted copy when the body moves, onto the survivor's
same-``ord``/same-text chunk when the body stays behind under the
tombstone — so a pinned ``pc<id>`` keeps resolving instead of dangling.

Why a sweep at all: ingest-time dedup (``db_writer.probe_existing`` on
pdf_sha256 / doi / arxiv / s2 / content_hash / paper_id) only misses a
second copy that shares *none* of those keys — a different file of the
same paper that resolved no DOI, or a different OCR of the same text.
Better ingest-time resolution shrinks that set but can't zero it, so the
periodic reconciliation (this module, run by ``paper_reconcile``) is the
safety net. Phase 3 covers the id-less title-only-stub class and
:func:`fold_stub_into_held_twin` the id-bearing one; near-dup detection
across two *held* copies with different OCR (SimHash/MinHash) is not
built.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Jsonb

from precis.errors import BadInput
from precis.identity import normalize_doi
from precis.ingest.pdf_sidecar import is_garbage_title, is_pii
from precis.store import Store, Tag
from precis.store._body_predicate import has_body_sql
from precis.store._identifiers_ops import _dropped_pairs
from precis.store._links_ops import _carry_notes_to_survivor
from precis.store.revision_context import trust_door
from precis.utils.title_merge import _family_agrees, _first_family, title_merge_refusal

log = logging.getLogger(__name__)

#: External identifier kinds that belong to the *paper*, so they move to
#: the survivor on a merge. Content-derived ids (cite_key, paper_id,
#: pub_id, pdf_sha256, content_hash) stay on the retired ref — they
#: describe *that* artifact — unless the survivor takes the duplicate's
#: body/PDF, in which case they re-home onto it
#: (:func:`_move_body_to_survivor`, :func:`_rehome_content_identifiers`).
_MIGRATABLE_ID_KINDS = (
    "doi",
    "arxiv",
    "s2",
    "pubmed",
    "pmcid",
    "openalex",
    "mag",
    "dblp",
)

#: Content-derived identifier kinds that follow the PDF / body to the survivor.
_PDF_ID_KINDS = ("pdf_sha256", "content_hash")
#: Single-valued per ref (the ``v_refs`` view reads them as scalar
#: subqueries), so they move only onto a survivor that holds none.
_SINGLE_ID_KINDS = ("paper_id", "pub_id")


def _rehome_content_identifiers(
    conn: Any,
    *,
    src_ref_id: int,
    dst_ref_id: int,
    dst_had_pdf: bool,
    dst_had_body: bool,
    moved_pdf_sha256: str | None = None,
) -> None:
    """Re-home the donor's content identifiers onto the target.

    Nothing constrains ``(ref_id, id_kind)`` — the pk is
    ``(id_kind, id_value)`` — so a target's own same-kind rows would
    double up with the re-homed ones (gr515805). Rows that name bytes
    or a body the target does not hold are stale: ``pdf_sha256`` on a
    pdf-less target, ``content_hash`` on a bodiless one (the hash
    covers the canonical body text, not file bytes). They are dropped
    first; the flags carry *pre-move* state because a pdf move
    rewrites ``refs.pdf_sha256`` ahead of this step.
    ``paper_id``/``pub_id`` are single-valued per ref (``v_refs`` reads
    them as scalars): each moves only onto a target that holds none of
    that kind — a target that has one keeps it and the donor's row
    stays behind.

    ``pdf_sha256`` rows are NOT blanket-moved (gr548255): a ref may
    hold several — one per attached file, only one of which is the
    pointer whose file the moving body was extracted from
    (``refs.pdf_sha256`` is that link; ``pdf_pages`` is the span on
    it). Only the ``moved_pdf_sha256`` row follows; the donor's other
    attachments stay claimed by the donor. ``None`` means no file
    moved, so every ``pdf_sha256`` row stays.
    """
    stale = [
        kind
        for kind, dst_had in (
            ("pdf_sha256", dst_had_pdf),
            ("content_hash", dst_had_body),
        )
        if not dst_had
    ]
    if stale:
        conn.execute(
            "DELETE FROM ref_identifiers WHERE ref_id = %s AND id_kind = ANY(%s)",
            (dst_ref_id, stale),
        )
    if moved_pdf_sha256 is not None:
        conn.execute(
            "UPDATE ref_identifiers SET ref_id = %s "
            "WHERE ref_id = %s AND id_kind = 'pdf_sha256' "
            "AND lower(id_value) = %s",
            (dst_ref_id, src_ref_id, moved_pdf_sha256.lower()),
        )
    held = {
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT id_kind FROM ref_identifiers "
            "WHERE ref_id = %s AND id_kind = ANY(%s)",
            (dst_ref_id, list(_SINGLE_ID_KINDS)),
        )
    }
    kinds = ["content_hash"] + [k for k in _SINGLE_ID_KINDS if k not in held]
    conn.execute(
        "UPDATE ref_identifiers SET ref_id = %s "
        "WHERE ref_id = %s AND id_kind = ANY(%s)",
        (dst_ref_id, src_ref_id, kinds),
    )


def pending_body_move(
    conn: Any, *, survivor_ref_id: int, duplicate_ref_id: int
) -> list[str]:
    """What :func:`_move_body_to_survivor` would move, without moving it
    (``"pdf"``, ``"body"``; empty when nothing is due). Lets a caller that
    must record the move before it happens (the garden merge's review row,
    gr548654) ask first."""
    rows = conn.execute(
        "SELECT ref_id, pdf_sha256, "
        f"       {has_body_sql('r')} "
        "  FROM refs r WHERE ref_id = ANY(%s)",
        ([survivor_ref_id, duplicate_ref_id],),
    ).fetchall()
    by_id = {int(r[0]): r for r in rows}
    sv, du = by_id.get(survivor_ref_id), by_id.get(duplicate_ref_id)
    if sv is None or du is None:
        return []
    return [
        *(["pdf"] if du[1] is not None and sv[1] is None else []),
        *(["body"] if du[2] and not sv[2] else []),
    ]


def _move_body_to_survivor(
    store: Store,
    *,
    survivor_ref_id: int,
    duplicate_ref_id: int,
    source: str,
    conn: Any,
) -> list[str]:
    """Move the duplicate's body and/or PDF onto a survivor that lacks them.

    Returns what moved (``"body"``, ``"pdf"``); empty when the survivor
    already holds whatever the duplicate has (the ordinary merge).

    * **body**: survivor has no ``ord >= 0`` chunk and the duplicate does.
      Converged on :func:`precis.ingest.body_ops.move_body` (gr515106):
      body chunks are append-only (INSERTed on the survivor, DELETEd on
      the duplicate — never UPDATEd), the derived rows (embeddings,
      summaries, keywords, citations, blobs, tags, review) copy onto the
      new chunk ids, and ``links`` chunk anchors re-point onto the copies
      instead of cascading away with the delete. The duplicate's cards
      (``ord < 0``) stay behind, the survivor keeps its own — its
      ``paper_note`` rows do not (``_carry_notes_to_survivor`` runs
      next, on every merge, not only when a body moves).
    * **pdf**: survivor has no ``pdf_sha256`` and the duplicate does:
      ``refs.pdf_sha256/pdf_pages/pdf_role`` move (the ``pdfs`` row and its
      stored file are keyed by sha, so the file follows the sha). A
      survivor that already holds a pdf keeps it — ``move_body`` moves
      the pointer only onto a pdf-less target.
    * Either move carries the content identifiers (``pdf_sha256``,
      ``content_hash``, and ``paper_id``/``pub_id`` when the survivor has
      none) so a re-ingest of the file probes onto the survivor; the
      survivor's own stale rows of those kinds are dropped first
      (:func:`_rehome_content_identifiers`, gr515805).
    """
    rows = conn.execute(
        "SELECT ref_id, pdf_sha256, pdf_pages, pdf_role, meta, "
        f"       {has_body_sql('r')} "
        "  FROM refs r WHERE ref_id = ANY(%s) FOR NO KEY UPDATE",
        ([survivor_ref_id, duplicate_ref_id],),
    ).fetchall()
    by_id = {int(r[0]): r for r in rows}
    sv, du = by_id.get(survivor_ref_id), by_id.get(duplicate_ref_id)
    if sv is None or du is None:
        return []
    move_body = bool(du[5]) and not sv[5]
    move_pdf = du[1] is not None and sv[1] is None
    moved: list[str] = []
    if du[5] and sv[5]:
        # Both hold a body, so the loser's chunks stay behind under its
        # tombstone — map each onto the survivor's same-position,
        # same-text chunk so a pinned pc<id> redirects instead of
        # dying (gr690836). Runs even when nothing else moves.
        from precis.ingest.body_ops import map_unmoved_body_chunks

        map_unmoved_body_chunks(
            conn, src_ref_id=duplicate_ref_id, dst_ref_id=survivor_ref_id
        )
    if not (move_body or move_pdf):
        return moved
    links_repointed = 0

    if move_body:
        # One implementation (gr515106): body_ops.move_body also moves the
        # pdf pointer when the survivor lacks one (move_pdf), re-homes the
        # content identifiers and carries the body-owned meta keys. Its
        # target must hold no live body — exactly this branch's predicate.
        # The copy's chunk_embeddings INSERT feeds one HNSW index
        # insertion per chunk — a large body outruns the role's
        # defensive statement_timeout, so the move takes the same 600 s
        # bound the MCP body doors set (gr516498).
        conn.execute("SET LOCAL statement_timeout = '600s'")
        from precis.ingest.body_ops import move_body as _ops_move_body

        report = _ops_move_body(
            src_ref_id=duplicate_ref_id,
            dst_ref_id=survivor_ref_id,
            conn=conn,
            redirect_chunks=True,
        )
        links_repointed = report.chunk_links
        if move_pdf:
            moved.append("pdf")
        moved.append("body")
    else:
        # pdf-only move: the survivor already holds a body (or the donor
        # holds none), so move_body can't serve — it copies the donor's
        # body chunks unconditionally. The pointer move stays inline.
        conn.execute(
            "UPDATE refs SET pdf_sha256 = NULL, updated_at = now() WHERE ref_id = %s",
            (duplicate_ref_id,),
        )
        conn.execute(
            "UPDATE refs SET pdf_sha256 = %s, pdf_pages = %s, "
            "pdf_role = COALESCE(%s, pdf_role), updated_at = now() "
            "WHERE ref_id = %s",
            (du[1], du[2], du[3], survivor_ref_id),
        )
        _rehome_content_identifiers(
            conn,
            src_ref_id=duplicate_ref_id,
            dst_ref_id=survivor_ref_id,
            dst_had_pdf=False,
            dst_had_body=bool(sv[5]),
            moved_pdf_sha256=str(du[1]),
        )
        moved.append("pdf")

    store.append_event(
        survivor_ref_id,
        source=source,
        event="body_moved_from_duplicate",
        payload={
            "duplicate_ref_id": duplicate_ref_id,
            "moved": moved,
            "chunk_links_repointed": links_repointed,
        },
        conn=conn,
    )
    return moved


@trust_door("computed")
def inherit_missing_identity(
    store: Store,
    *,
    survivor_ref_id: int,
    loser_ref_id: int,
    source: str,
    conn: Any,
) -> list[str]:
    """Copy the loser's title and authors onto the survivor where it has none.

    Fill-only, never overwrite: a blank survivor title takes the loser's
    non-blank title; a survivor with no ``paper_authors`` rows and an empty
    ``refs.authors`` takes the loser's byline. DOIs and other external ids
    already move with the identifier migration at both call sites. Call
    before the loser is retired (gr353777: a fetched PDF superseding a stub
    left the surviving ref titleless). Returns the field names filled.
    """
    s = conn.execute(
        "SELECT title, authors FROM refs WHERE ref_id = %s AND retired_at IS NULL",
        (survivor_ref_id,),
    ).fetchone()
    lo = conn.execute(
        "SELECT title, authors FROM refs WHERE ref_id = %s", (loser_ref_id,)
    ).fetchone()
    if s is None or lo is None:
        return []
    filled: list[str] = []
    lo_title = (lo[0] or "").strip()
    if not (s[0] or "").strip() and lo_title and not _title_is_junk(lo_title):
        # A stub titled by its own cite_key (e.g. "krishnan97") is a
        # placeholder, not a title.
        keys = {
            str(r[0]).strip().lower()
            for r in conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'cite_key'",
                (loser_ref_id,),
            )
        }
        if lo_title.lower() not in keys:
            store.chunks.set_ref_title(survivor_ref_id, lo[0], source=source, conn=conn)
            filled.append("title")
    if lo[1] and not s[1]:
        has_rows = conn.execute(
            "SELECT 1 FROM paper_authors WHERE ref_id = %s LIMIT 1",
            (survivor_ref_id,),
        ).fetchone()
        if has_rows is None:
            # Verbatim row copy (per-row source/orcid/verified_at); the
            # jsonb projection is the loser's, which was derived from them.
            copied = conn.execute(
                "INSERT INTO paper_authors (ref_id, position, given, middle, "
                "family, name_raw, orcid, openalex_author_id, person_ref_id, "
                "source, verified_at) "
                "SELECT %s, position, given, middle, family, name_raw, orcid, "
                "openalex_author_id, person_ref_id, source, verified_at "
                "FROM paper_authors WHERE ref_id = %s",
                (survivor_ref_id, loser_ref_id),
            ).rowcount
            if copied:
                conn.execute(
                    "UPDATE refs SET authors = (SELECT authors FROM refs "
                    "WHERE ref_id = %s), updated_at = now() WHERE ref_id = %s",
                    (loser_ref_id, survivor_ref_id),
                )
                filled.append("authors")
    if "authors" in filled:
        # The survivor just gained a real byline — a junk-mint cite_key
        # (anon*/user*/the*) goes with it (gr521515). In-transaction:
        # only the identifier flips + event here; the PDF keeps its
        # storage path (the authoritative lookup). The loser's own
        # non-junk key is adopted before a suffix mints — drafts citing
        # it keep resolving after the loser retires.
        from precis.store.paper_rekey import remint_junk_cite_key

        remint_junk_cite_key(
            store,
            survivor_ref_id,
            source=source,
            conn=conn,
            adopt_from_ref_id=loser_ref_id,
        )
    return filled


def _cleared_mark(conn: Any, ref_id: int) -> dict[str, Any]:
    """The ref's ``meta.cleared_identifiers`` dict, ``{}`` when absent or
    malformed (gr515246)."""
    row = conn.execute(
        "SELECT meta->'cleared_identifiers' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()
    return dict(row[0]) if row and isinstance(row[0], dict) else {}


def _mark_values(entry: Any) -> set[str] | None:
    """The recorded ``id_value`` set of one marker entry, or ``None`` for
    a legacy scheme-only mark (value unknowable — pre-dates the
    ``values`` field, gr515246)."""
    if not isinstance(entry, dict):
        return None
    vs = entry.get("values")
    if isinstance(vs, list):
        return {str(v) for v in vs}
    if entry.get("value"):
        return {str(entry["value"])}
    return None


def _drop_cleared_loser_rows(
    conn: Any, *, survivor_ref_id: int, loser_ref_id: int
) -> None:
    """Delete the loser's migratable-kind identifier rows whose value the
    survivor's operator already cleared — run BEFORE the identifier
    migration, so they can't ride across (gr515246). Per *value*: a
    loser's row the human never cleared isn't touched. Legacy
    scheme-only marks (value unknowable) still drop the whole scheme —
    resurrection is the worse error. DOI rows and legacy marker values
    compare in canonical form."""
    cleared = _cleared_mark(conn, survivor_ref_id)
    for scheme, entry in cleared.items():
        if scheme not in _MIGRATABLE_ID_KINDS:
            continue
        values = _mark_values(entry)
        if values:
            if scheme == "doi":
                values = {normalize_doi(v) or v for v in values}
            conn.execute(
                "DELETE FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = %s "
                "  AND CASE WHEN id_kind = 'doi' "
                "           THEN ref_identifiers_doi_canonical(id_value) "
                "                = ANY(%s) "
                "           ELSE id_value = ANY(%s) END",
                (loser_ref_id, scheme, list(values), list(values)),
            )
        elif values is None:
            conn.execute(
                "DELETE FROM ref_identifiers WHERE ref_id = %s AND id_kind = %s",
                (loser_ref_id, scheme),
            )


def _drop_dropped_loser_rows(
    conn: Any, *, survivor_ref_id: int, loser_ref_id: int
) -> None:
    """Delete the loser's migratable-kind identifier rows whose
    ``(scheme, value)`` pair the survivor suppressed via
    ``drop_identifier`` — run BEFORE the identifier migration, so a
    deliberately dropped value can't ride across (gr517591; same
    anti-resurrection rule as :func:`_drop_cleared_loser_rows`, keyed
    per value). DOIs compare in canonical form and other schemes
    compare lowercase, accounting for legacy rows and markers."""
    dropped = _dropped_pairs(conn, survivor_ref_id)
    for scheme, values in dropped.items():
        if scheme not in _MIGRATABLE_ID_KINDS or not values:
            continue
        conn.execute(
            "DELETE FROM ref_identifiers "
            "WHERE ref_id = %s AND id_kind = %s "
            "  AND CASE WHEN id_kind = 'doi' "
            "           THEN ref_identifiers_doi_canonical(id_value) "
            "                = ANY(%s) "
            "           ELSE lower(id_value) = ANY(%s) END",
            (loser_ref_id, scheme, list(values), list(values)),
        )


def _merge_dropped_markers(
    conn: Any, *, survivor_ref_id: int, loser_ref_id: int
) -> None:
    """Union the loser's ``meta.dropped_identifiers`` onto the survivor
    (gr517591): a value the loser's operator dropped stays suppressed on
    the merged ref — keep the survivor's own stamp where both dropped
    the same pair."""
    row = conn.execute(
        "SELECT meta->'dropped_identifiers' FROM refs WHERE ref_id = %s",
        (loser_ref_id,),
    ).fetchone()
    loser_mark = row[0] if row else None
    if not isinstance(loser_mark, dict) or not loser_mark:
        return
    own_row = conn.execute(
        "SELECT meta->'dropped_identifiers' FROM refs WHERE ref_id = %s",
        (survivor_ref_id,),
    ).fetchone()
    own_mark = own_row[0] if own_row else None
    merged: dict[str, Any] = dict(own_mark) if isinstance(own_mark, dict) else {}
    for scheme, vals in loser_mark.items():
        if not isinstance(vals, dict):
            continue
        own_vals = merged.get(scheme)
        # Per-value union, the survivor's stamp winning a shared pair —
        # a top-level ``||`` would drop the survivor's other values
        # under a scheme the loser also marked.
        merged[scheme] = {**vals, **(own_vals if isinstance(own_vals, dict) else {})}
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(coalesce(meta, '{}'::jsonb), "
        "  '{dropped_identifiers}', %s::jsonb) WHERE ref_id = %s",
        (Jsonb(merged), survivor_ref_id),
    )


def _union_cleared_entry(own: Any, loser: Any) -> Any:
    """Merge the loser's marker entry into the survivor's own entry for
    the same scheme: keep the survivor's record (``by``/``at``), union
    the recorded ``values`` so neither cleared ``id_value`` is forgotten
    (gr515246)."""
    if not isinstance(own, dict) or not isinstance(loser, dict):
        return loser
    merged = dict(own)
    merged.pop("value", None)
    union = (_mark_values(own) or set()) | (_mark_values(loser) or set())
    if union:
        merged["values"] = sorted(union)
    return merged


def _merge_cleared_markers(
    conn: Any, *, survivor_ref_id: int, loser_ref_id: int
) -> None:
    """Carry the loser's ``meta.cleared_identifiers`` onto the survivor,
    per cleared *value* (gr515246).

    For each marked scheme:

    * the survivor holds no identifier row of that scheme → the mark
      unions across (the clear blocks re-derivation on the merged ref);
    * the survivor holds the very ``id_value`` the human cleared → that
      row is deleted (it may have just migrated off the loser) and the
      mark unions across;
    * the survivor holds a *different* value → it is the survivor's own
      identifier, not the cleared one: no union, no delete. Legacy
      scheme-only marks (no recorded ``values``) take this lane too —
      unverifiable, so nothing is dropped.

    Restricted to :data:`_MIGRATABLE_ID_KINDS`: content-derived schemes
      (``cite_key``/``paper_id``/…) never merge and their marks stay on
    the loser. Dropped rows also lose the ``meta.<scheme>`` display
    ghost (``doi``/``arxiv``, mirroring ``_stamp_cleared``).
    """
    loser_mark = _cleared_mark(conn, loser_ref_id)
    if not loser_mark:
        return
    held: dict[str, set[str]] = {}
    for kind, value in conn.execute(
        "SELECT id_kind, id_value FROM ref_identifiers WHERE ref_id = %s",
        (survivor_ref_id,),
    ).fetchall():
        # doi compares canonically: marker values are post-normalisation,
        # a legacy row can still be non-canonical (the DELETE below
        # matches with ref_identifiers_doi_canonical the same way).
        v = str(value)
        held.setdefault(str(kind), set()).add(
            (normalize_doi(v) or v.lower()) if str(kind) == "doi" else v
        )
    surv_mark = _cleared_mark(conn, survivor_ref_id)
    changed = False
    drop: dict[str, set[str]] = {}
    for scheme, entry in loser_mark.items():
        if scheme not in _MIGRATABLE_ID_KINDS:
            continue
        own = held.get(scheme) or set()
        values = _mark_values(entry)
        if values is not None and scheme == "doi":
            values = {normalize_doi(v) or v.lower() for v in values}
        if not own:
            surv_mark[scheme] = _union_cleared_entry(surv_mark.get(scheme), entry)
            changed = True
        elif values is not None and values & own:
            # Only the matching rows go — other values of the same scheme
            # are the survivor's own.
            drop[scheme] = values & own
            surv_mark[scheme] = _union_cleared_entry(surv_mark.get(scheme), entry)
            changed = True
    for scheme, vals in drop.items():
        conn.execute(
            "DELETE FROM ref_identifiers "
            "WHERE ref_id = %s AND id_kind = %s "
            "  AND CASE WHEN id_kind = 'doi' "
            "           THEN ref_identifiers_doi_canonical(id_value) "
            "                = ANY(%s) "
            "           ELSE id_value = ANY(%s) END",
            (survivor_ref_id, scheme, list(vals), list(vals)),
        )
        if scheme in ("doi", "arxiv"):
            conn.execute(
                "UPDATE refs SET meta = meta - %s::text "
                "WHERE ref_id = %s AND kind = 'paper' "
                "AND meta ? %s::text",
                (scheme, survivor_ref_id, scheme),
            )
    if changed:
        conn.execute(
            "UPDATE refs SET meta = jsonb_set("
            "  coalesce(meta, '{}'::jsonb), '{cleared_identifiers}', %s::jsonb) "
            "WHERE ref_id = %s",
            (Jsonb(surv_mark), survivor_ref_id),
        )


def _drop_redundant_doi_rows(conn: Any, *, ref_id: int | None = None) -> None:
    """Keep one spelling per DOI on each ref, preferring the canonical row."""
    conn.execute(
        "DELETE FROM ref_identifiers a USING ref_identifiers b "
        "WHERE b.ref_id = a.ref_id "
        "  AND (%s::bigint IS NULL OR a.ref_id = %s) "
        "  AND a.id_kind = 'doi' AND b.id_kind = 'doi' "
        "  AND a.id_value <> ref_identifiers_doi_canonical(a.id_value) "
        "  AND ref_identifiers_doi_canonical(a.id_value) "
        "      = ref_identifiers_doi_canonical(b.id_value) "
        "  AND (b.id_value = ref_identifiers_doi_canonical(b.id_value) "
        "       OR a.id_value < b.id_value)",
        (ref_id, ref_id),
    )


def _move_external_identifiers(
    conn: Any,
    *,
    survivor_ref_id: int,
    loser_ref_id: int,
    kinds: tuple[str, ...] = _MIGRATABLE_ID_KINDS,
) -> None:
    """Move identifiers after locking both refs, collapsing canonical DOI twins.

    The write trigger canonicalises DOIs even on a ref_id-only update.
    Remove equivalent loser rows first to avoid primary-key collisions.
    """
    conn.execute(
        "DELETE FROM ref_identifiers d USING ref_identifiers s "
        " WHERE d.ref_id = %s AND s.ref_id = %s "
        "   AND d.id_kind = s.id_kind AND d.id_kind = ANY(%s) "
        "   AND CASE WHEN d.id_kind = 'doi' "
        "            THEN ref_identifiers_doi_canonical(d.id_value) "
        "                 = ref_identifiers_doi_canonical(s.id_value) "
        "            ELSE d.id_value = s.id_value END",
        (loser_ref_id, survivor_ref_id, list(kinds)),
    )
    # A value the survivor's operator deliberately cleared must not ride
    # across on the duplicate's rows — the move below would resurrect the
    # very identifier the human removed (gr515246).
    _drop_cleared_loser_rows(
        conn, survivor_ref_id=survivor_ref_id, loser_ref_id=loser_ref_id
    )
    _drop_dropped_loser_rows(
        conn, survivor_ref_id=survivor_ref_id, loser_ref_id=loser_ref_id
    )
    _drop_redundant_doi_rows(conn, ref_id=loser_ref_id)
    conn.execute(
        "UPDATE ref_identifiers SET ref_id = %s "
        "WHERE ref_id = %s AND id_kind = ANY(%s)",
        (survivor_ref_id, loser_ref_id, list(kinds)),
    )


@trust_door("computed")
def merge_duplicate(
    store: Store,
    *,
    survivor_ref_id: int,
    duplicate_ref_id: int,
    source: str,
    reason: str,
    conn: Any,
) -> int:
    """Fold ``duplicate_ref_id`` into ``survivor_ref_id`` (must run in a tx).

    Migrates external identifiers + links to the survivor, records the
    ``supersedes`` edge + ``meta.superseded_by`` + audit events, and
    soft-deletes the duplicate. When the survivor lacks a body and/or PDF
    that the duplicate holds, those move too
    (:func:`_move_body_to_survivor`, gr479362); a survivor that already has
    them keeps them and the duplicate's stay behind. The duplicate's
    ``paper_note`` chunks always carry over
    (:func:`_carry_notes_to_survivor`, gr521094) — cards don't. Mirrors
    :func:`precis.ingest.add._reconcile_orphan_stub`.
    """
    if survivor_ref_id == duplicate_ref_id:
        raise ValueError("merge_duplicate: survivor and duplicate are the same ref")

    # Lock both refs rows first, in id order: set_ref_identifier and
    # clear_ref_identifier take refs before ref_identifiers, and this
    # fold writes ref_identifiers before the marker union writes refs —
    # without a common first lock the two orders deadlock (gr515246).
    conn.execute(
        "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) "
        "ORDER BY ref_id FOR NO KEY UPDATE",
        ([survivor_ref_id, duplicate_ref_id],),
    )

    _move_external_identifiers(
        conn, survivor_ref_id=survivor_ref_id, loser_ref_id=duplicate_ref_id
    )
    # A rekeyed loser's ``cite_key_alias`` redirects follow too
    # (gr521515): left on the retired ref they stop resolving, breaking
    # drafts that cite the loser's old keys. The survivor may already
    # hold the same alias value — drop the loser's copy first (the PK
    # is (id_kind, id_value); first claim wins, the survivor's alias
    # points at the same ref set anyway). The moved set is recorded on
    # the loser (meta.rehomed_cite_key_aliases, stamped at the record
    # call below) so a restore puts them back on the loser — not left
    # claiming the survivor.
    conn.execute(
        "DELETE FROM ref_identifiers d USING ref_identifiers s "
        " WHERE d.ref_id = %s AND s.ref_id = %s "
        "   AND d.id_kind = 'cite_key_alias' AND s.id_kind = 'cite_key_alias' "
        "   AND d.id_value = s.id_value",
        (duplicate_ref_id, survivor_ref_id),
    )
    moved_aliases = [
        str(r[0])
        for r in conn.execute(
            "UPDATE ref_identifiers SET ref_id = %s "
            "WHERE ref_id = %s AND id_kind = 'cite_key_alias' "
            "RETURNING id_value",
            (survivor_ref_id, duplicate_ref_id),
        ).fetchall()
    ]
    _merge_cleared_markers(
        conn, survivor_ref_id=survivor_ref_id, loser_ref_id=duplicate_ref_id
    )
    _merge_dropped_markers(
        conn, survivor_ref_id=survivor_ref_id, loser_ref_id=duplicate_ref_id
    )
    # (a2) Body / PDF → a survivor that lacks them (gr479362).
    moved = _move_body_to_survivor(
        store,
        survivor_ref_id=survivor_ref_id,
        duplicate_ref_id=duplicate_ref_id,
        source=source,
        conn=conn,
    )
    # pc<old> handles the merge just made resolvable: every copied
    # body chunk (the move) and every tombstoned chunk the survivor
    # holds the same text for (the no-move map) wrote a
    # ``chunk_supersede`` row (gr690836).
    row = conn.execute(
        "SELECT count(*) FROM chunk_supersede "
        "WHERE src_ref_id = %s AND dst_ref_id = %s",
        (duplicate_ref_id, survivor_ref_id),
    ).fetchone()
    chunk_redirects = int(row[0]) if row else 0
    # (a3) Notes → survivor, on every merge (gr521094): the ord<0 band
    # never moves with a body, and the loser retires either way — left
    # behind, its notes become unreachable.
    notes_carried = _carry_notes_to_survivor(
        conn,
        survivor_ref_id=survivor_ref_id,
        loser_ref_id=duplicate_ref_id,
    )
    # (b) Graph edges → survivor (self-loops + dup rows dropped internally).
    migrated = store.migrate_links(duplicate_ref_id, survivor_ref_id, conn=conn)
    # (b2) Repoint bib entries that already resolved to the loser — else
    # they keep citing a soft-deleted ref forever (nothing else re-checks
    # a bib entry once match_conf is set; see resolve.py's retired_at
    # guard for the belt-and-suspenders side of this).
    conn.execute(
        "UPDATE paper_bib_entries SET held_ref_id = %s WHERE held_ref_id = %s",
        (survivor_ref_id, duplicate_ref_id),
    )
    # (b3) Fill what the survivor lacks (title/authors) from the loser.
    inherit_missing_identity(
        store,
        survivor_ref_id=survivor_ref_id,
        loser_ref_id=duplicate_ref_id,
        source=source,
        conn=conn,
    )
    # (b4) A junk-mint survivor key adopts the loser's non-junk key — on
    # every merge, not only when (b3) just inherited the byline
    # (gr524022: a survivor that already had authors kept ``dr00`` while
    # the loser's real key died on the tombstone). No-op when the
    # survivor's key isn't junk-shaped.
    from precis.store.paper_rekey import (
        record_rehomed_cite_keys,
        remint_junk_cite_key,
    )

    remint_junk_cite_key(
        store,
        survivor_ref_id,
        source=source,
        conn=conn,
        adopt_from_ref_id=duplicate_ref_id,
    )
    # (b5) The loser's live ``cite_key`` rows re-home on the survivor as
    # ``cite_key_alias`` redirects (gr524022): a draft's
    # ``\cite{<loserkey>}`` must keep resolving after the tombstone, and
    # the value stays reserved against re-minting. When the remint
    # adopted a key outright its rows already moved — this no-ops then.
    # The moved set is stamped on the loser (meta.rehomed_cite_keys) so
    # restore moves back exactly those keys — never a survivor-owned or
    # another loser's alias.
    rehomed = [
        str(r[0])
        for r in conn.execute(
            "DELETE FROM ref_identifiers "
            "WHERE ref_id = %s AND id_kind = 'cite_key' RETURNING id_value",
            (duplicate_ref_id,),
        ).fetchall()
    ]
    for key_value in rehomed:
        conn.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
            "VALUES ('cite_key_alias', %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (key_value, survivor_ref_id, source),
        )
    record_rehomed_cite_keys(
        conn, duplicate_ref_id, rehomed, rehomed_aliases=moved_aliases
    )
    # (c) supersedes edge + provenance on the loser.
    store.add_link(
        src_ref_id=survivor_ref_id,
        dst_ref_id=duplicate_ref_id,
        relation="supersedes",
        set_by="system",
        conn=conn,
    )
    store.stamp_ref_meta(
        duplicate_ref_id,
        {"superseded_by": survivor_ref_id, "dedup": reason},
        conn=conn,
    )
    # (d) soft-delete + audit both sides.
    store.retire_ref(duplicate_ref_id, conn=conn)
    store.append_event(
        survivor_ref_id,
        source=source,
        event="duplicate_merged",
        payload={
            "duplicate_ref_id": duplicate_ref_id,
            "reason": reason,
            **({"moved": moved} if moved else {}),
            **({"notes": notes_carried} if notes_carried else {}),
            **({"chunk_redirects": chunk_redirects} if chunk_redirects else {}),
        },
        conn=conn,
    )
    store.append_event(
        duplicate_ref_id,
        source=source,
        event="soft_deleted_duplicate",
        payload={"duplicate_of": survivor_ref_id, "reason": reason},
        conn=conn,
    )
    log.info(
        "dedup: merged duplicate ref_id=%s into survivor ref_id=%s (%s)",
        duplicate_ref_id,
        survivor_ref_id,
        reason,
    )
    return migrated


def merge_refs(
    store: Store,
    victim_ref_id: int,
    survivor_ref_id: int,
    *,
    source: str = "web-resolve",
    reason: str = "duplicate pair folded via the web resolver",
) -> int:
    """Absorb ``victim_ref_id`` into ``survivor_ref_id`` and retire the victim.

    The duplicate-paper resolver's primitive (same DOI / arXiv held
    twice). Delegates to :func:`merge_duplicate` in one transaction
    (gr524021/22): links migrate onto the survivor, the migratable
    external identifiers move with it (the uniqueness check ignores
    ``retired_at``, so a bare soft-delete would leave them claimed),
    the victim's ``cite_key`` re-homes as a ``cite_key_alias``
    redirect, a junk survivor key adopts the victim's real one, and
    the victim is soft-deleted with the ``supersedes`` edge +
    ``meta.superseded_by`` pointer + audit events a handle follows to
    the survivor — the old hand-rolled fold left a half-tombstone that
    resolved to ``NotFound``.

    Lives at the ingest layer, not on ``Store``: the fold needs ingest
    machinery (body moves, junk-title heuristics) and store is the
    bottom layer (import-linter contract).

    Returns the number of migrated link rows. Raises ``BadInput`` on a
    self-merge and ``NotFound`` (from ``store.retire_ref``) if the
    victim is missing or already deleted.
    """
    if victim_ref_id == survivor_ref_id:
        raise BadInput("cannot merge a ref into itself")
    with store.tx() as conn:
        return merge_duplicate(
            store,
            survivor_ref_id=survivor_ref_id,
            duplicate_ref_id=victim_ref_id,
            source=source,
            reason=reason,
            conn=conn,
        )


def find_half_tombstones(
    store: Store, *, kind: str = "paper", ref_id: int | None = None
) -> list[int]:
    """Retired ``kind`` refs with no ``meta.superseded_by`` and no
    ``ref_identifiers`` rows — the signature the pre-gr524021
    ``merge_refs`` fold left (links migrated, identifiers dropped, no
    supersede pointer). A plain delete keeps its identifiers, so a
    zero-identifier tombstone is a fold-repair candidate: repair one
    with ``edit(args={'redirect_to': <survivor>, 'reason': …})``.
    ``ref_id`` narrows the sweep to one ref — the door's
    zero-identifier check is ``ref.id in find_half_tombstones(...)``."""
    sql = (
        "SELECT r.ref_id FROM refs r "
        "WHERE r.retired_at IS NOT NULL AND r.kind = %s "
        "AND r.meta->>'superseded_by' IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM ref_identifiers ri "
        "               WHERE ri.ref_id = r.ref_id) "
    )
    params: tuple[Any, ...] = (kind,)
    if ref_id is not None:
        sql += "AND r.ref_id = %s "
        params = (kind, ref_id)
    with store.pool.connection() as conn:
        rows = conn.execute(sql + "ORDER BY r.ref_id", params).fetchall()
    return [int(r[0]) for r in rows]


# ---------------------------------------------------------------------------
# Survivor selection
# ---------------------------------------------------------------------------


@dataclass
class _Cand:
    ref_id: int
    title: str
    n_authors: int
    has_ext_id: bool
    has_pdf: bool = False
    #: Has extracted text (a body chunk at ``ord >= 0``) — distinct from
    #: ``has_pdf``: a promoted ref can hold bytes and no text (gr453860).
    has_body: bool = False


def _title_is_junk(title: str | None) -> bool:
    t = (title or "").strip()
    return not t or is_pii(t) or is_garbage_title(t)


def pick_survivor(cands: list[_Cand]) -> int:
    """Pick the survivor of a duplicate group.

    Priority (best first): has an external id (DOI/arXiv/…) → non-junk
    title → most authors → lowest ref_id. Never "lowest id alone" — that
    was the deleted ``dedupe-papers`` bug that would keep junk over the
    canonical.
    """
    return min(
        cands,
        key=lambda c: (
            not c.has_ext_id,  # False (has id) sorts first
            _title_is_junk(c.title),  # False (good title) sorts first
            -c.n_authors,  # more authors first
            c.ref_id,  # stable tiebreak
        ),
    ).ref_id


# ---------------------------------------------------------------------------
# Phase 2 — standing reconciliation sweep
# ---------------------------------------------------------------------------


@dataclass
class ReconcileOutcome:
    survivor_ref_id: int
    duplicate_ref_ids: list[int]
    key: str  # the shared value (pdf_sha256 / lowercase DOI) the group collapsed on
    key_label: str = "pdf_sha256"  # what `key` names, for display
    #: Set when the group was left live for human review instead of
    #: merged — the corroboration gate refused it (gr501446).
    skipped: str | None = None

    def line(self) -> str:
        dups = ", ".join(f"#{d}" for d in self.duplicate_ref_ids)
        if self.skipped is not None:
            return (
                f"SKIP   #{self.survivor_ref_id} vs {dups} "
                f"({self.key_label} {self.key[:24]}…; {self.skipped})"
            )
        return (
            f"MERGE  survivor #{self.survivor_ref_id} <- {dups} "
            f"({self.key_label} {self.key[:24]}…)"
        )


_GROUPS_SQL = """
    SELECT pdf_sha256, array_agg(ref_id ORDER BY ref_id) AS ids
      FROM refs
     WHERE kind = 'paper' AND retired_at IS NULL AND pdf_sha256 IS NOT NULL
     GROUP BY pdf_sha256
    HAVING count(*) > 1
     ORDER BY pdf_sha256
"""


def _candidates(store: Store, conn: Any, ref_ids: list[int]) -> list[_Cand]:
    """Build survivor-rule candidates for a group of ref_ids."""
    rows = conn.execute(
        "SELECT r.ref_id, r.title, "
        "       jsonb_array_length(COALESCE(r.authors, '[]'::jsonb)) AS n_auth, "
        "       EXISTS (SELECT 1 FROM ref_identifiers ri "
        "               WHERE ri.ref_id = r.ref_id "
        "                 AND ri.id_kind = ANY(%s)) AS has_id, "
        "       r.pdf_sha256 IS NOT NULL AS has_pdf, "
        f"       {has_body_sql('r')} AS has_body "
        "FROM refs r WHERE r.ref_id = ANY(%s)",
        (list(_MIGRATABLE_ID_KINDS), ref_ids),
    ).fetchall()
    return [
        _Cand(
            ref_id=int(r[0]),
            title=r[1] or "",
            n_authors=int(r[2]),
            has_ext_id=r[3],
            has_pdf=r[4],
            has_body=r[5],
        )
        for r in rows
    ]


def reconcile_by_pdf_sha256(
    store: Store,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    source: str = "reconcile",
) -> list[ReconcileOutcome]:
    """Collapse live paper refs that share a ``pdf_sha256`` (same file).

    Picks the survivor per :func:`pick_survivor` and merges the rest in.
    Dry-run (default) reports the planned merges without writing. Returns
    one :class:`ReconcileOutcome` per duplicate group acted on.
    """
    with store.pool.connection() as conn:
        groups = conn.execute(_GROUPS_SQL).fetchall()
    if limit:
        groups = groups[:limit]

    outcomes: list[ReconcileOutcome] = []
    for sha, ids in groups:
        ref_ids = [int(i) for i in ids]
        with store.pool.connection() as conn:
            cands = _candidates(store, conn, ref_ids)
        if len(cands) < 2:
            continue
        survivor = pick_survivor(cands)
        dups = [c.ref_id for c in cands if c.ref_id != survivor]
        if dry_run:
            outcomes.append(ReconcileOutcome(survivor, dups, sha))
            continue
        try:
            with store.tx() as conn:
                for dup in dups:
                    merge_duplicate(
                        store,
                        survivor_ref_id=survivor,
                        duplicate_ref_id=dup,
                        source=source,
                        reason="reconcile-pdf-sha256",
                        conn=conn,
                    )
            outcomes.append(ReconcileOutcome(survivor, dups, sha))
        except Exception:
            log.exception("reconcile: group %s failed", sha[:12])
    return outcomes


# ---------------------------------------------------------------------------
# DOI-case reconciliation — collapse refs that share a DOI modulo case
# ---------------------------------------------------------------------------

#: Live paper refs whose DOI is the *same* modulo case as another live paper's.
#: These are the stub↔ingested-paper duplicates that the exact-match stub
#: upgrade missed because one side stored a publisher-cased DOI. Grouped on the
#: lowercase form so `.../d19-1371` and `.../D19-1371` land together.
_DOI_CASE_GROUPS_SQL = """
    SELECT lower(ri.id_value) AS ldoi,
           array_agg(DISTINCT ri.ref_id ORDER BY ri.ref_id) AS ids
      FROM ref_identifiers ri
      JOIN refs r ON r.ref_id = ri.ref_id
     WHERE ri.id_kind = 'doi'
       AND r.kind = 'paper'
       AND r.retired_at IS NULL
     GROUP BY lower(ri.id_value)
    HAVING count(DISTINCT ri.ref_id) > 1
     ORDER BY lower(ri.id_value)
"""


def pick_survivor_keep_chunks(cands: list[_Cand]) -> int:
    """Survivor selection that keeps the ingested (chunked) copy.

    A DOI-case duplicate group is almost always one PDF-less stub plus one
    fully-ingested paper. The stub carries the DOI too, so :func:`pick_survivor`
    (which weighs external-id presence first) can't tell them apart — and its
    author/id tiebreaks could keep the empty stub. Here the copy that actually
    holds the *text* wins: restrict to the refs with body chunks when any has
    them (a markup-ingested ref with no PDF outranks a bodiless PDF-carrying
    one — gr453860), else to the refs with a PDF (the bytes are still worth
    keeping), then fall back to the ordinary survivor rule within that set
    (or the whole group if none has either — both are stubs, either is fine).
    """
    body_bearing = [c for c in cands if c.has_body]
    pdf_bearing = [c for c in cands if c.has_pdf]
    return pick_survivor(body_bearing or pdf_bearing or cands)


def _normalize_doi_rows(conn: Any) -> int:
    """Canonicalise every stored DOI in ``ref_identifiers``; return rows changed.

    The canonical form is ``ref_identifiers_doi_canonical`` — lowercase
    plus trailing citation punctuation stripped (0358 builds on 0049's
    lowercase-only rule). Two steps, both collision-safe:

    1. Collapse equivalent spellings held by the same ref.
    2. Canonicalise only rows with no other spelling of the same DOI.
       Leave unresolved collisions visible for explicit repair, including
       groups where neither spelling is canonical yet.
    """
    _drop_redundant_doi_rows(conn)
    cur = conn.execute(
        "UPDATE ref_identifiers r "
        "   SET id_value = ref_identifiers_doi_canonical(r.id_value) "
        " WHERE r.id_kind = 'doi' "
        "   AND r.id_value <> ref_identifiers_doi_canonical(r.id_value) "
        "   AND NOT EXISTS ("
        "       SELECT 1 FROM ref_identifiers t "
        "        WHERE t.id_kind = 'doi' "
        "          AND t.id_value <> r.id_value "
        "          AND ref_identifiers_doi_canonical(t.id_value) "
        "              = ref_identifiers_doi_canonical(r.id_value))"
    )
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


#: DOI storage-guard CHECKs the reconcile sweep promotes once the corpus
#: is canonical-clean: 0049's lowercase rule and 0358's full-canonical
#: rule (canonical implies lowercase, so one cleanliness probe serves
#: both).
_DOI_GUARD_CONSTRAINTS = ("ref_identifiers_doi_lc", "ref_identifiers_doi_clean")


def _maybe_validate_doi_constraint(conn: Any) -> bool:
    """Promote the DOI guard CHECKs from NOT VALID once clean.

    Migrations 0049 and 0358 added their constraints ``NOT VALID``
    because the legacy non-canonical DOI rows would fail an immediate
    validation. Once a reconcile pass has canonicalised every stored
    DOI, the constraints can be validated so they are enforced for
    existing rows too — turning the manual post-deploy step into
    something the nightly sweep finishes itself. Idempotent: skips a
    constraint already validated (or absent) and stops entirely when
    any non-canonical DOI remains (e.g. an un-merged group left by a
    ``--limit`` run). Returns True only when it actually validated.
    """
    remaining = conn.execute(
        "SELECT 1 FROM ref_identifiers "
        "WHERE id_kind = 'doi' "
        "  AND id_value <> ref_identifiers_doi_canonical(id_value) LIMIT 1"
    ).fetchone()
    if remaining is not None:
        return False
    validated = False
    for name in _DOI_GUARD_CONSTRAINTS:
        row = conn.execute(
            "SELECT convalidated FROM pg_constraint WHERE conname = %s", (name,)
        ).fetchone()
        if row is None or row[0]:
            continue
        # VALIDATE is DDL: owner DSN only since db-own. The nightly
        # reconcile runs as precis_system, so it reports instead of
        # failing on "must be owner".
        from precis.store.ownership import owner_refusal

        refusal = owner_refusal(
            conn, "public.ref_identifiers", purpose=f"validating {name}"
        )
        if refusal is not None:
            log.info(
                "reconcile: constraint %s ready to validate, skipped — %s",
                name,
                refusal,
            )
            continue
        conn.execute(f"ALTER TABLE ref_identifiers VALIDATE CONSTRAINT {name}")
        log.info("reconcile: validated %s constraint", name)
        validated = True
    return validated


def _doi_case_corroborated(conn: Any, a_id: int, b_id: int) -> bool:
    """True when a DOI-case pair still looks like one work, not just one DOI.

    The group key is only a DOI match modulo case — a typo'd or
    publisher-reused DOI groups unrelated papers (gr501446: pa42498 was
    merged into pa44470 — same year, entirely different titles). Require
    the same corroboration the other merge paths demand before folding:
    trigram title similarity at :data:`_TITLE_AUTO_SIM`, or an agreeing
    first-author family name with years within ±1. Missing evidence (a
    blank/junk title, a NULL year, no authors) fails closed — the group is
    left live and flagged for review rather than merged on a maybe.
    """
    rows = conn.execute(
        "SELECT ref_id, title, year, authors FROM refs WHERE ref_id = ANY(%s)",
        ([a_id, b_id],),
    ).fetchall()
    by_id = {int(r[0]): r for r in rows}
    a, b = by_id.get(a_id), by_id.get(b_id)
    if a is None or b is None:
        return False
    ta, tb = (a[1] or "").strip(), (b[1] or "").strip()
    if ta and tb and not (_title_is_junk(ta) or _title_is_junk(tb)):
        row = conn.execute("SELECT similarity(%s, %s)", (ta, tb)).fetchone()
        if row and row[0] is not None and float(row[0]) >= _TITLE_AUTO_SIM:
            return True
    fa, fb = _first_family(a[3]), _first_family(b[3])
    if fa and fa == fb and a[2] is not None and b[2] is not None:
        return abs(int(a[2]) - int(b[2])) <= 1
    return False


_DOI_CASE_REVIEW_SOURCE = "reconcile:doi-case-review"
_DOI_CASE_REVIEW_TAG = "paper-doi-case-review"


def _raise_doi_case_review(
    store: Store, *, ref_ids: list[int], cdoi: str
) -> int | None:
    """File a ``STATUS:open`` review todo for a skipped DOI-canonical group.

    Deduped on ``(source, doi)`` like ``raise_junk_title_papers``: an open
    (or human-closed non-``done``) todo already covering the group is not
    re-filed, so the nightly sweep doesn't re-raise it every pass. Returns
    the todo ref_id, or ``None`` when one already stands.
    """
    from precis.config import load_config
    from precis.utils.handle_registry import format_handle

    with store.tx() as conn:
        standing = conn.execute(
            "SELECT 1 FROM refs t "
            "WHERE t.kind = 'todo' AND t.retired_at IS NULL "
            "  AND t.meta->>'source' = %s AND t.meta->>'doi' = %s "
            "  AND NOT EXISTS (SELECT 1 FROM ref_tags rt "
            "    JOIN tags tg USING (tag_id) "
            "    WHERE rt.ref_id = t.ref_id "
            "      AND tg.namespace = 'STATUS' AND tg.value = 'done')",
            (_DOI_CASE_REVIEW_SOURCE, cdoi),
        ).fetchone()
        if standing is not None:
            return None
        handles = ", ".join(format_handle("paper", i) for i in ref_ids)
        todo_ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=(
                f"Review DOI duplicate group on {cdoi}: {handles} — "
                "the refs share a DOI modulo case but title/authors do not "
                "corroborate them as one work (a DOI typo or publisher "
                "reuse). Merge by hand only if they really are the same "
                "paper (gr501446)."
            ),
            meta={
                "source": _DOI_CASE_REVIEW_SOURCE,
                "doi": cdoi,
                "ref_ids": sorted(ref_ids),
            },
            conn=conn,
        )
        store.add_tag(
            todo_ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        for tag in (_DOI_CASE_REVIEW_TAG, f"waiting-for:{load_config().owner}"):
            store.add_tag(
                todo_ref.id, Tag.parse_strict(tag), set_by="system", conn=conn
            )
    return todo_ref.id


def reconcile_by_doi_case(
    store: Store,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    source: str = "reconcile",
) -> list[ReconcileOutcome]:
    """Collapse corroborated live paper refs sharing a DOI modulo case.

    Punctuation-equivalent pairs are left for explicit review and merge.
    An apply pass also canonicalises stored DOI rows with no collision.
    Dry-run reports planned case merges without writing.
    """
    with store.pool.connection() as conn:
        groups = conn.execute(_DOI_CASE_GROUPS_SQL).fetchall()
    if limit:
        groups = groups[:limit]

    outcomes: list[ReconcileOutcome] = []
    for cdoi, ids in groups:
        ref_ids = [int(i) for i in ids]
        with store.pool.connection() as conn:
            cands = _candidates(store, conn, ref_ids)
        if len(cands) < 2:
            continue
        survivor = pick_survivor_keep_chunks(cands)
        dups = [c.ref_id for c in cands if c.ref_id != survivor]
        with store.pool.connection() as conn:
            uncorroborated = [
                d for d in dups if not _doi_case_corroborated(conn, survivor, d)
            ]
        if uncorroborated:
            outcomes.append(
                ReconcileOutcome(
                    survivor,
                    dups,
                    cdoi,
                    key_label="doi",
                    skipped=f"uncorroborated: {uncorroborated}",
                )
            )
            if not dry_run:
                _raise_doi_case_review(
                    store, ref_ids=[survivor, *uncorroborated], cdoi=cdoi
                )
            continue
        if dry_run:
            outcomes.append(ReconcileOutcome(survivor, dups, cdoi, key_label="doi"))
            continue
        try:
            with store.tx() as conn:
                for dup in dups:
                    merge_duplicate(
                        store,
                        survivor_ref_id=survivor,
                        duplicate_ref_id=dup,
                        source=source,
                        reason="reconcile-doi-case",
                        conn=conn,
                    )
            outcomes.append(ReconcileOutcome(survivor, dups, cdoi, key_label="doi"))
        except Exception:
            log.exception("reconcile: doi group %s failed", cdoi[:24])

    # Lone non-canonical DOIs (no duplicate twin) still need canonicalising
    # so the constraints can be validated. Safe and idempotent; runs once
    # per pass.
    if not dry_run:
        try:
            with store.tx() as conn:
                _normalize_doi_rows(conn)
        except Exception:
            log.exception("reconcile: doi-case normalize sweep failed")
        # Once every DOI is canonical, promote the NOT-VALID guards so they
        # are enforced retroactively — the nightly sweep finishes the job.
        try:
            with store.tx() as conn:
                _maybe_validate_doi_constraint(conn)
        except Exception:
            log.exception("reconcile: doi-case constraint validate failed")
    return outcomes


# ---------------------------------------------------------------------------
# DOI trailing-junk audit — the stored rows the canonical guard rejects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DoiTrailingJunkRow:
    """One stored DOI with trailing citation punctuation.

    A twin identifies a different live paper holding the canonical DOI,
    when this row also belongs to a live paper.
    """

    ref_id: int
    id_value: str  # as stored — the dirty spelling
    canonical: str  # ref_identifiers_doi_canonical(id_value)
    twin_ref_id: int | None

    def line(self) -> str:
        twin = (
            f", canonical twin on #{self.twin_ref_id} — merge candidate"
            if self.twin_ref_id is not None
            else ""
        )
        return f"DOI    #{self.ref_id} {self.id_value!r} -> {self.canonical!r}{twin}"


#: Stored trailing junk, independent of case and leading whitespace.
_DOI_TRAILING_JUNK_SQL = """
    SELECT ri.ref_id, ri.id_value,
           ref_identifiers_doi_canonical(ri.id_value) AS canonical,
           (SELECT t.ref_id
              FROM ref_identifiers t
              JOIN refs tr ON tr.ref_id = t.ref_id
             WHERE t.id_kind = 'doi'
               AND t.id_value = ref_identifiers_doi_canonical(ri.id_value)
               AND t.ref_id <> ri.ref_id
               AND r.kind = 'paper' AND tr.kind = 'paper'
               AND r.retired_at IS NULL AND tr.retired_at IS NULL
             LIMIT 1) AS twin_ref_id
      FROM ref_identifiers ri
      JOIN refs r ON r.ref_id = ri.ref_id
     WHERE ri.id_kind = 'doi'
       AND lower(ltrim(ri.id_value, E' \\t\\n\\r\\f\\x0b'))
           <> ref_identifiers_doi_canonical(ri.id_value)
     ORDER BY ri.id_value
"""


def audit_doi_trailing_junk(
    store: Store, *, limit: int | None = None
) -> list[DoiTrailingJunkRow]:
    """Audit trailing punctuation, whitespace and unmatched closing brackets.

    Includes retired refs. A live paper with a canonical twin can be
    reviewed for an explicit ``merge_into``.
    """
    sql = _DOI_TRAILING_JUNK_SQL + (" LIMIT %s" if limit else "")
    params: tuple[Any, ...] = (limit,) if limit else ()
    with store.pool.connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        DoiTrailingJunkRow(
            ref_id=int(r[0]),
            id_value=str(r[1]),
            canonical=str(r[2]),
            twin_ref_id=int(r[3]) if r[3] is not None else None,
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Title-similarity reconciliation — the Phase 3 near-duplicate case
# ---------------------------------------------------------------------------
#
# A title-only stub (no DOI/arXiv/S2 to collapse on) minted for a paper we
# already hold slips past every identifier-based path above — its
# title-derived cite_key can't collide with the held paper's author key.
# Only a fuzzy title match catches it.
#
# The narrow-gate principle (it has to be TRUE, not just tidy): we only
# retire a stub when the survivor is a paper we *demonstrably have* — a
# pdf_sha256 AND real body chunks (a bare held-flag on a never-ingested ref
# is not enough) — and the title/year match is high-confidence. This pass
# only touches **id-less** stubs. Identifier-bearing stubs can fold during
# acquire using the identifier resolver's title.

#: Auto-merge floor: trigram title similarity at/above this (with a
#: compatible year) folds the stub into the held paper unattended.
_TITLE_AUTO_SIM = 0.85
#: Review floor: matches in ``[_TITLE_REVIEW_SIM, _TITLE_AUTO_SIM)`` — or
#: high-similarity matches whose years disagree — are surfaced, never
#: auto-merged.
_TITLE_REVIEW_SIM = 0.6

#: The ``meta.title_reconcile_sig`` value a stub row must carry to count
#: as already compared (gr812717): the pass's held-set signature joined
#: to a hash of the stub's own match inputs, so a corrected title, year
#: or authors invalidates the stamp the same as a held-set change
#: (review td812974). The JSON array preserves field boundaries and NULLs.
_WANT_SIG_SQL = "%s || '|' || md5(jsonb_build_array(r.title, r.year, r.authors)::text)"

#: Live, id-less, PDF-less paper stubs — the only refs this pass may retire.
#: (A stub carrying any external id is reconcile-able by the DOI/pdf paths
#: and chaseable by fetch_oa, so it's out of scope here.) The
#: ``title_reconcile_sig`` clause skips stubs already compared against the
#: current held set and their own current inputs (gr812717); the ``%s OR``
#: disjunct is the full-manual-view escape (``pending_only=False``).
#: Candidates run least-recently-attempted first — ``title_reconcile_at``
#: is the resume cursor — so progress survives a held-set change instead
#: of restarting at the lowest ref_id.
_TITLE_STUB_SQL = f"""
    SELECT r.ref_id, r.title, r.year, r.authors, {_WANT_SIG_SQL}
      FROM refs r
     WHERE r.kind = 'paper' AND r.retired_at IS NULL
       AND r.pdf_sha256 IS NULL AND r.title IS NOT NULL
       AND NOT EXISTS (
             SELECT 1 FROM ref_identifiers ri
              WHERE ri.ref_id = r.ref_id AND ri.id_kind = ANY(%s))
       AND (%s OR r.meta->>'title_reconcile_sig' IS DISTINCT FROM {_WANT_SIG_SQL})
     ORDER BY CASE WHEN %s AND jsonb_typeof(r.meta->'title_reconcile_at') = 'number'
                   THEN (r.meta->>'title_reconcile_at')::float8 END
              ASC NULLS FIRST,
              r.ref_id ASC
     LIMIT %s
"""

#: Signature of "the current set of held papers" a stub's
#: ``meta.title_reconcile_sig`` stamp is checked against (gr812717).
#: Hash eligible IDs and match inputs in ref_id order. A body gain/loss
#: can swap members without touching refs, and unrelated ref edits do
#: not affect matching. Per-row hashes keep the aggregate compact.
_HELD_SET_SIG_SQL = (
    "SELECT md5(coalesce(string_agg("
    "    md5(jsonb_build_array(r.ref_id, r.title, r.year, r.authors)::text), "
    "    '' ORDER BY r.ref_id), '')) FROM refs r "
    "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
    "  AND r.pdf_sha256 IS NOT NULL AND r.title IS NOT NULL "
    f"  AND {has_body_sql('r')}"
)

#: ``refs.meta`` key holding the signature a stub was last compared
#: against (gr812717): ``<held-set sig>|<md5 of the stub's match
#: inputs>`` — a mismatch on either half re-compares the stub.
_TITLE_RECONCILE_SIG_KEY = "title_reconcile_sig"
#: ``refs.meta`` key holding the compare time (epoch seconds) — the
#: resume cursor the bounded pass orders by, so progress survives a
#: held-set change (review td812974).
_TITLE_RECONCILE_AT_KEY = "title_reconcile_at"


@dataclass
class TitleMatchReview:
    """A stub↔held fuzzy-title pair in the review band (not auto-merged)."""

    stub_ref_id: int
    held_ref_id: int
    sim: float
    stub_title: str
    # 'low-similarity' | title_merge_refusal reason ('short-title',
    # 'year-unknown', 'year-mismatch', 'author-mismatch')
    reason: str

    def line(self) -> str:
        return (
            f"REVIEW stub #{self.stub_ref_id} ~ held #{self.held_ref_id} "
            f"(sim {self.sim:.2f}, {self.reason}): {self.stub_title[:48]}"
        )


def reconcile_by_title_similarity(
    store: Store,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    source: str = "reconcile",
    review_out: list[TitleMatchReview] | None = None,
    pending_only: bool = True,
) -> list[ReconcileOutcome]:
    """Fold id-less title-only stubs into the held paper they duplicate.

    For each live, PDF-less, identifier-less paper stub, find the best
    trigram-title match among *held* papers. A match at/above
    :data:`_TITLE_AUTO_SIM` that also passes :func:`title_merge_refusal`
    (>=5 title tokens, matching known years, agreeing first author)
    auto-merges (the held copy is always the survivor). Matches in the
    review band — lower similarity, or high similarity the corroboration
    gate refuses — are appended
    to ``review_out`` (when provided) and never merged. Dry-run (default)
    plans the merges without writing. Returns one :class:`ReconcileOutcome`
    per auto-merged stub.

    Bounded (gr812717): ``limit`` caps the stubs compared this call, and
    each compared stub is stamped ``meta.title_reconcile_sig`` with the
    signature it was judged against — the held-set signature plus a hash
    of the stub's own title/year/authors — and
    ``meta.title_reconcile_at`` with the compare time. A stub whose
    stamp still matches is skipped wholesale; the rest run
    least-recently-attempted first, so the pass resumes where it stopped
    and progress survives a held-set change (review td812974) instead of
    rescanning the whole stub backlog from the top. A failed merge clears
    the signature and advances the attempt time so it stays eligible
    behind older attempts. ``pending_only``
    (default) is that bounded worker sweep; ``False`` re-compares every
    stub — the slower full view a manual review run wants. The per-stub
    probe uses the indexable ``title %`` operator (transaction-local
    ``pg_trgm.similarity_threshold``); ``similarity()`` stays in the
    select list only.
    """
    # Read the held signature, stub inputs and probes from one snapshot.
    # Release it before applying merges or stamping progress.
    with store.tx() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        # A bare aggregate (no GROUP BY) always returns exactly one row.
        sig_row = conn.execute(_HELD_SET_SIG_SQL).fetchone()
        assert sig_row is not None
        held_sig = sig_row[0]
        stubs = conn.execute(
            _TITLE_STUB_SQL,
            (
                held_sig,
                list(_MIGRATABLE_ID_KINDS),
                not pending_only,
                held_sig,
                pending_only,
                limit if limit is not None and limit > 0 else None,
            ),
        ).fetchall()
        # The original CLI accepted negative limits as Python slice endpoints.
        if limit is not None and limit < 0:
            stubs = stubs[:limit]

        # The threshold is transaction-local for the pooled connection.
        conn.execute(
            "SELECT set_config('pg_trgm.similarity_threshold', %s, true)",
            (str(_TITLE_REVIEW_SIM),),
        )
        matches = [
            conn.execute(
                "SELECT r.ref_id, r.year, similarity(r.title, %s) AS sim, "
                "       r.title, r.authors "
                "FROM refs r "
                "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
                "  AND r.pdf_sha256 IS NOT NULL AND r.title IS NOT NULL "
                "  AND r.title %% %s "
                # The survivor must have both a PDF and body chunks.
                f"  AND {has_body_sql('r')} "
                "ORDER BY sim DESC, r.ref_id ASC LIMIT 1",
                (stub_title, stub_title),
            ).fetchone()
            for _, stub_title, _, _, _ in stubs
        ]

    def stamp(stub_ref_id: int, want_sig: str | None) -> None:
        if not dry_run:
            store.stamp_ref_meta(
                stub_ref_id,
                {
                    _TITLE_RECONCILE_SIG_KEY: want_sig,
                    _TITLE_RECONCILE_AT_KEY: time.time(),
                },
            )

    outcomes: list[ReconcileOutcome] = []
    for stub, row in zip(stubs, matches, strict=True):
        stub_id, stub_title, stub_year, stub_authors, want_sig = stub
        stub_id = int(stub_id)
        if row is None:
            stamp(stub_id, want_sig)
            continue
        held_id, held_year, sim = int(row[0]), row[1], float(row[2])
        held_title, held_authors = row[3], row[4]
        if held_id == stub_id:  # defensive; a stub has no PDF so can't self-match
            stamp(stub_id, want_sig)
            continue
        refusal = title_merge_refusal(
            stub_title, stub_year, stub_authors, held_title, held_year, held_authors
        )
        if sim >= _TITLE_AUTO_SIM and refusal is None:
            if dry_run:
                outcomes.append(
                    ReconcileOutcome(held_id, [stub_id], stub_title[:24], "title")
                )
                continue
            try:
                with store.tx() as conn:
                    merge_duplicate(
                        store,
                        survivor_ref_id=held_id,
                        duplicate_ref_id=stub_id,
                        source=source,
                        reason="reconcile-title",
                        conn=conn,
                    )
                outcomes.append(
                    ReconcileOutcome(held_id, [stub_id], stub_title[:24], "title")
                )
            except Exception:
                log.exception("reconcile: title stub #%s failed", stub_id)
                stamp(stub_id, None)
            continue
        if review_out is not None:
            review_out.append(
                TitleMatchReview(
                    stub_ref_id=stub_id,
                    held_ref_id=held_id,
                    sim=sim,
                    stub_title=stub_title or "",
                    reason=refusal if refusal is not None else "low-similarity",
                )
            )
        stamp(stub_id, want_sig)
    return outcomes


def _external_id_sets(conn: Any, ref_ids: list[int]) -> dict[int, dict[str, set[str]]]:
    """Each ref's external-paper identifiers — ``{ref_id: {kind: {values}}}``.

    DOIs canonicalise and every value lowercases so a same-kind disjoint
    pair of sets means the two records claim different works — the fold's
    identifier veto. A shared value can't arise: ``ref_identifiers``'s
    ``(id_kind, id_value)`` pk lets one value live on only one ref.
    """
    rows = conn.execute(
        "SELECT ref_id, id_kind, id_value FROM ref_identifiers "
        "WHERE ref_id = ANY(%s) AND id_kind = ANY(%s)",
        (ref_ids, list(_MIGRATABLE_ID_KINDS)),
    ).fetchall()
    out: dict[int, dict[str, set[str]]] = {}
    for rid, kind, value in rows:
        v = str(value)
        if str(kind) == "doi":
            v = normalize_doi(v) or v
        out.setdefault(int(rid), {}).setdefault(str(kind), set()).add(v.lower())
    return out


def fold_stub_into_held_twin(
    store: Store,
    stub_ref_id: int,
    *,
    resolved_title: str,
    source: str,
    conn: Any,
    stub_authors: Any = None,
    resolver_authors: Any = None,
) -> int | None:
    """Fold an identifier-bearing PDF-less stub into the held paper it duplicates.

    ``reconcile_by_title_similarity`` only sees identifier-less stubs, and
    the mint-time title guard only runs for identifier-less asks, so a held
    paper that never recorded its arXiv/DOI id (gr784146: ``pa714242`` held
    in full, ``pa35377`` the arXiv stub) leaves an id-asking acquire minting
    or re-pinning a second record. Match the identifier resolver's title against *held*
    papers (PDF and body chunks) with the same corroboration the mint-time
    guard uses (>=5 title tokens, years within 1 — a missing year needs sim
    >= 0.95 — agreeing first author) and merge the stub into the match.

    The resolver title is required because stub titles can come from hints.
    ``resolver_authors`` — the byline the DOI/arXiv resolver returned for
    this identifier — is the fold's first author evidence; a supplied
    byline (``stub_authors``, which may seed the cite key) or the stub's
    stored one only corroborates when the resolver is silent, so a matching
    hint can't mask a conflicting resolver author. A conflicting stored
    first author vetoes the fold outright, and a held candidate carrying a
    *different* value of an identifier kind the stub holds (another arXiv
    id, another DOI) is skipped — merging would put both ids on one record.

    Returns the survivor's ref id, or ``None`` when the ref is not a live
    PDF-less stub or no corroborated twin exists. Must run in a tx.
    """
    if not resolved_title.strip():
        return None
    row = conn.execute(
        "SELECT year, authors FROM refs "
        "WHERE ref_id = %s AND kind = 'paper' AND retired_at IS NULL "
        "  AND pdf_sha256 IS NULL",
        (stub_ref_id,),
    ).fetchone()
    if row is None:
        return None
    year, stored_authors = row
    stored_family = _first_family(stored_authors)
    cands = conn.execute(
        "SELECT r.ref_id, r.title, r.year, r.authors, similarity(r.title, %s) "
        "FROM refs r "
        "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
        "  AND r.pdf_sha256 IS NOT NULL AND r.title IS NOT NULL "
        "  AND r.ref_id <> %s AND similarity(r.title, %s) >= 0.85 "
        f"  AND {has_body_sql('r')} "
        "ORDER BY 5 DESC, r.ref_id ASC LIMIT 5",
        (resolved_title, stub_ref_id, resolved_title),
    ).fetchall()
    id_sets = _external_id_sets(conn, [stub_ref_id, *(int(c[0]) for c in cands)])
    stub_ids = id_sets.get(stub_ref_id, {})
    for cid, ctitle, cyear, cauthors, csim in cands:
        held_ids = id_sets.get(int(cid), {})
        if any(
            kind in held_ids and stub_ids[kind].isdisjoint(held_ids[kind])
            for kind in stub_ids
        ):
            continue
        held_family = _first_family(cauthors)
        if (
            stored_family
            and held_family
            and not _family_agrees(stored_family, held_family)
        ):
            continue
        if (
            title_merge_refusal(
                resolved_title,
                year,
                resolver_authors or stub_authors or stored_authors,
                ctitle,
                cyear,
                cauthors,
                sim=float(csim),
                unknown_year_min_sim=0.95,
            )
            is None
        ):
            merge_duplicate(
                store,
                survivor_ref_id=int(cid),
                duplicate_ref_id=stub_ref_id,
                source=source,
                reason=f"stub title-matches held paper (sim {float(csim):.2f})",
                conn=conn,
            )
            return int(cid)
    return None


__all__ = [
    "DoiTrailingJunkRow",
    "ReconcileOutcome",
    "TitleMatchReview",
    "audit_doi_trailing_junk",
    "fold_stub_into_held_twin",
    "merge_duplicate",
    "merge_refs",
    "pick_survivor",
    "pick_survivor_keep_chunks",
    "reconcile_by_doi_case",
    "reconcile_by_pdf_sha256",
    "reconcile_by_title_similarity",
    "title_merge_refusal",
]

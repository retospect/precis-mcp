"""Paper-dedup reconcile pass — run the duplicate reconcilers on a cadence.

The ``precis reconcile-duplicates`` CLI has always been **manual only**;
nothing scheduled ran it, so duplicate paper refs accumulated until an
operator remembered to sweep. This pass wires the same reconcilers into
the system worker at a low cadence so the corpus self-heals:

* :func:`reconcile_by_title_similarity` — the motivating case: an id-less
  title-only stub minted for a paper we already hold (no shared
  identifier to collapse on). Auto-merges the high-confidence band only;
  the ambiguous band is logged, never merged. The id-bearing twin folds
  at acquire time instead (:func:`precis.ingest.dedup.fold_stub_into_held_twin`,
  gr784146).
* :func:`reconcile_by_pdf_sha256` / :func:`reconcile_by_doi_case` — the
  identifier/file duplicate classes. Idempotent and cheap once the corpus
  is clean.
* The :mod:`precis.ingest.paper_hygiene` heals, after the merges —
  including the junk-title pair:
  :func:`~precis.ingest.paper_hygiene.repair_junk_title_papers` attempts
  each unflagged junk title (markup render → DOI registries → S2 title
  search → the paper's own front matter) and stamps terminal outcomes —
  diverting OCR-concatenated multi-article bodies (gr658650) to the
  body-split route before any registry lookup;
  :func:`~precis.ingest.paper_hygiene.raise_junk_title_papers` then files
  a title-review batch row only for papers carrying that stamp, or a
  ``paper-needs-split`` todo when the body is a spliced scanned
  issue (gr658690, journaled by
  :func:`~precis.ingest.paper_hygiene.flag_spliced_issue_papers`) or
  reads as 2+ OCR-concatenated articles (gr658650, detected by the
  body's chunk-keyword divergence);
  :func:`~precis.ingest.paper_hygiene.repair_front_matter_metadata`
  backfills ``year``/``authors`` on papers the cascade already touched
  (the chunk-0 cover states both beside the title it repaired,
  gr658886). All are
  SQL-only except :func:`~precis.ingest.paper_hygiene.heal_bodiless_pdfs`,
  which may re-run Marker over a held PDF: that leg is capped per pass
  (``PRECIS_BODILESS_HEAL_EXTRACT_PER_PASS``, default 5, ``0`` = judge
  only) and runs Marker in a killable subprocess, so one pass costs the
  lock-holding node a few bounded model runs, not an hour of residency.

Two guards keep it from being expensive or racy:

* **Cadence throttle.** A ``paper_reconcile:last_run`` marker in
  ``app_state`` gates the whole pass to once per
  ``PRECIS_PAPER_RECONCILE_REFRESH_HOURS`` (default 24). Between runs the
  pass is a single cheap ``app_state`` read, so the per-minute worker loop
  doesn't re-scan the corpus.
* **Single-runner advisory lock.** The reconcile writes corpus-wide (not
  node-local like ``corpus_reconcile``), so a **transaction-scoped**
  ``pg_try_advisory_xact_lock`` — held inside one open transaction that
  spans the whole pass — ensures only one cluster node runs a given pass
  even if two clear the throttle in the same tick. A miss simply idles. A
  *session*-scoped lock is unsafe here: through pgbouncer
  ``pool_mode=transaction`` the backend holding a session lock is recycled
  at each transaction boundary (and with autocommit, that's every
  statement), so a peer's acquire landing on the shared backend gets a
  re-entrant false success and both nodes run. The xact lock is pinned to
  its transaction's backend for the pass and auto-releases on commit.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import psycopg

from precis import settings
from precis.store import Store
from precis.utils.db import with_tcp_keepalive
from precis.workers import _throttle
from precis.workers.runner import BatchResult

log = logging.getLogger(__name__)

#: Fixed signed-bigint key for the single-runner advisory lock. Arbitrary
#: constant, namespaced away from the pdf_sha256-derived ingest keys.
_LOCK_KEY = 0x70_61_70_72_65_63_00_01 - 2**63  # "papr ec\x00\x01", mapped signed
#: app_state key holding the ISO-8601 timestamp of the last completed pass.
_STATE_KEY = "paper_reconcile:last_run"
#: Env var + default for the cadence throttle (see :func:`_throttle.due`).
_REFRESH_ENV_VAR = "PRECIS_PAPER_RECONCILE_REFRESH_HOURS"
_DEFAULT_REFRESH_HOURS = 24.0
# Max junk-title todos filed per pass (gr477964).
_TITLE_FIX_PER_PASS = 10
# Max front-matter metadata sweeps per pass (gr658886) — SQL-only, no
# network, so a backlog still drains within a couple of passes.
_FRONT_MATTER_PER_PASS = 50
# Max id-less stubs the title reconcile compares per pass (gr812717).
# Each compare is one index-served trigram probe now, and the per-stub
# held-set stamp is the resume cursor — the backlog trickles instead of
# rescanning every stub every run.
_TITLE_SIM_PER_PASS = 500


def _due(store: Store) -> bool:
    """True when the throttle window has elapsed since the last pass."""
    return _throttle.due(store, _STATE_KEY, _REFRESH_ENV_VAR, _DEFAULT_REFRESH_HOURS)


def run_paper_reconcile_pass(store: Store, *, limit: int | None = None) -> BatchResult:
    """Run the duplicate reconcilers if due; otherwise no-op.

    ``claimed`` / ``ok`` count units of work this pass — duplicate refs
    merged, hygiene heals, junk-title repair attempts and title-fix todos
    filed; ``failed`` stays 0 (a merge that raises is logged inside the
    reconciler and just doesn't count). Idle passes (throttled or
    lock-contended) return all zeros.
    """
    idle = BatchResult(handler="paper_reconcile", claimed=0, ok=0, failed=0)
    if not store.dsn or not _due(store):
        return idle
    dsn = store.dsn

    from precis.ingest.dedup import (
        TitleMatchReview,
        reconcile_by_doi_case,
        reconcile_by_pdf_sha256,
        reconcile_by_title_similarity,
    )

    # Single-runner lock: hold pg_try_advisory_xact_lock inside ONE open
    # transaction on a dedicated connection for the whole pass. The lock is
    # transaction-scoped, so pgbouncer keeps the backend pinned for the
    # duration and it auto-releases on commit/rollback (no explicit unlock,
    # no leak if the process dies). A session lock would be recycled at the
    # first transaction boundary under transaction pooling — see the module
    # docstring. The dedicated conn only holds the lock; the reconcile work
    # runs on the ``store`` pool.
    conn = psycopg.connect(with_tcp_keepalive(dsn))
    try:
        with conn.transaction():
            row = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s)", (_LOCK_KEY,)
            ).fetchone()
            if not (row and row[0]):
                return idle  # another node owns the sweep this cycle

            review: list[TitleMatchReview] = []
            title_outcomes = reconcile_by_title_similarity(
                store,
                dry_run=False,
                limit=min(limit or _TITLE_SIM_PER_PASS, _TITLE_SIM_PER_PASS),
                review_out=review,
            )
            pdf_outcomes = reconcile_by_pdf_sha256(store, dry_run=False, limit=limit)
            doi_outcomes = reconcile_by_doi_case(store, dry_run=False, limit=limit)

            # Deterministic hygiene heals (run after the merges so a fresh
            # supersede/soft-delete is picked up the same pass).
            from precis.corpus_layout import corpus_roots_from_env
            from precis.ingest.paper_hygiene import (
                bodiless_extract_per_pass,
                close_resolved_title_fix_todos,
                collapse_superseded_chains,
                flag_spliced_issue_papers,
                heal_bodiless_pdfs,
                heal_drifted_cards,
                heal_partial_body_papers,
                metadata_hygiene_stats,
                migrate_dangling_paper_links,
                raise_junk_title_papers,
                repair_front_matter_metadata,
                repair_junk_title_papers,
                requeue_stranded_fetches,
            )
            from precis.ingest.paper_review import consolidate_legacy_paper_reviews
            from precis.secrets import get_secret

            healed_cards = heal_drifted_cards(store, dry_run=False, limit=limit)
            collapsed = collapse_superseded_chains(store, dry_run=False, limit=limit)
            relinked = migrate_dangling_paper_links(store, dry_run=False, limit=limit)
            requeued = requeue_stranded_fetches(store, dry_run=False, limit=limit)
            # Staged agent uploads (gr517423 slice 6): staging parts,
            # nonce tombstones and un-attached PDFs older than 24 h —
            # files only, never pdfs rows; a no-op where
            # PRECIS_UPLOAD_STAGING is unset.
            from precis.ingest.pdf_upload import sweep_stale_uploads

            uploads_swept = sweep_stale_uploads()
            if uploads_swept:
                log.info(
                    "paper_reconcile: swept %d stale upload artifact(s)",
                    uploads_swept,
                )
            # Bodiless PDFs (gr453860): the one heal that may run Marker.
            # Capped per pass so the lock-holding node spends at most a
            # few model runs; verdicts (preview / missing / unreadable)
            # are uncapped and journalled once.
            bodiless = heal_bodiless_pdfs(
                store,
                corpus_dirs=corpus_roots_from_env(),
                dry_run=False,
                limit=limit,
                extract_limit=bodiless_extract_per_pass(),
            )
            bodiless_judged: list[Any] = [
                o for o in bodiless if o.outcome != "deferred"
            ]
            # Partial bodies (gr464259): at most one re-fetch per ref, then
            # a terminal ``body:partial`` flag; SQL-only, no model run.
            partial = heal_partial_body_papers(store, dry_run=False, limit=limit)
            bodiless_judged += [o for o in partial if o.outcome != "pending"]
            # Junk titles get a repair attempt first (gr500372): resolve
            # the real title via the stored DOI (Crossref, then OpenAlex)
            # or an S2 title search over the stripped export name +
            # first-page body lines. Spliced scanned issues are flagged
            # before the cascade runs so the cascade skips them (no title
            # exists to resolve) and the owner queue routes them to a
            # split todo (gr658690), not a title-fix todo.
            # Capped per pass so a backlog trickles into the queue
            # instead of flooding it on the first run after deploy.
            spliced = flag_spliced_issue_papers(store, dry_run=False, limit=limit)
            if spliced:
                log.info(
                    "paper_reconcile: flagged %d spliced-issue paper(s)",
                    len(spliced),
                )
            repaired = repair_junk_title_papers(
                store,
                dry_run=False,
                limit=min(limit or _TITLE_FIX_PER_PASS, _TITLE_FIX_PER_PASS),
                mailto=(settings.get_str("contact.crossref_mailto") or "").strip(),
                email=(settings.get_str("contact.polite_email") or "").strip(),
                s2_api_key=get_secret("SEMANTIC_SCHOLAR_API_KEY", store=store) or "",
            )
            # Per-paper verdicts first (gr508499): each line carries the
            # action + miss/park reason, so a stuck paper is diagnosable
            # from worker_logs alone — no todo-text-vs-display diffing.
            for o in repaired:
                log.info("paper_reconcile: junk-title %s", o.line())
            repaired_n = sum(
                1
                for o in repaired
                if o.action
                in ("markup", "crossref", "openalex", "title", "front-matter")
            )
            # Unconditional (gr508499): an aggregate even at zero attempts,
            # and the word "junk-title" so the q='junk' worker_logs probe
            # the doctor tick uses can't miss the leg entirely.
            split_n = sum(1 for o in repaired if o.action == "split")
            log.info(
                "paper_reconcile: junk-title repair — %d fixed, %d merged, "
                "%d parked, %d failed of %d attempted%s",
                repaired_n,
                sum(1 for o in repaired if o.action == "merged"),
                sum(1 for o in repaired if o.action == "parked"),
                sum(1 for o in repaired if o.action == "failed"),
                len(repaired),
                f", {split_n} diverted to body-split" if split_n else "",
            )
            # gr658659: close todos whose title enrichment already fixed.
            stale_closed = close_resolved_title_fix_todos(
                store, dry_run=False, limit=limit
            )
            if stale_closed:
                log.info(
                    "paper_reconcile: auto-closed title-fix todos for %d paper(s)",
                    len(stale_closed),
                )
            raised = raise_junk_title_papers(
                store,
                dry_run=False,
                limit=min(limit or _TITLE_FIX_PER_PASS, _TITLE_FIX_PER_PASS),
            )
            if raised:
                log.info("paper_reconcile: raised %d junk-title paper(s)", len(raised))
            consolidate_legacy_paper_reviews(store)
            # Papers the cascade already concluded on (title repaired or
            # stamped failed) still carry ingest's guessed year/byline —
            # mine them off the same chunk-0 front matter the title came
            # from (gr658886). SQL-only; stamps front_matter_v once read.
            fm_repaired = repair_front_matter_metadata(
                store,
                dry_run=False,
                limit=min(limit or _FRONT_MATTER_PER_PASS, _FRONT_MATTER_PER_PASS),
            )
            for o in fm_repaired:
                log.info("paper_reconcile: front-matter %s", o.line())
            stats = metadata_hygiene_stats(store)
            store.set_setting(_STATE_KEY, datetime.now(UTC).isoformat())

            merged = sum(
                len(o.duplicate_ref_ids)
                for o in (*title_outcomes, *pdf_outcomes, *doi_outcomes)
            )
            if (
                merged
                or review
                or healed_cards
                or collapsed
                or relinked
                or requeued
                or bodiless_judged
            ):
                log.info(
                    "paper_reconcile: merged %d duplicate ref(s) "
                    "(%d title, %d pdf_sha256, %d doi-case); %d flagged for review; "
                    "healed %d card(s), collapsed %d chain(s), migrated %d link(s), "
                    "re-queued %d stranded fetch(es), judged %d bodiless PDF(s)",
                    merged,
                    len(title_outcomes),
                    len(pdf_outcomes),
                    len(doi_outcomes),
                    len(review),
                    len(healed_cards),
                    len(collapsed),
                    len(relinked),
                    len(requeued),
                    len(bodiless_judged),
                )
            for r in review:
                log.info("paper_reconcile: %s", r.line())
            log.info(
                "paper_hygiene: authors structured %d/%d (%.1f%%), "
                "entry_type %d/%d (%.1f%%), journal %d/%d (%.1f%%), "
                "%d heuristic-sourced, %d junk author entr(y/ies)%s",
                stats.structured_authors_papers,
                stats.authored_papers,
                stats.structured_authors_pct,
                stats.entry_type_papers,
                stats.total_papers,
                stats.entry_type_pct,
                stats.journal_papers,
                stats.total_papers,
                stats.journal_pct,
                stats.heuristic_source_papers,
                stats.junk_author_entries,
                f" (sampled first {stats.junk_sample_papers} authored papers)"
                if stats.junk_sample_bounded
                else "",
            )
            # gr508499: repair attempts and filed title-fix todos ARE the
            # pass's work — leaving them out of claimed/ok read as "the
            # pass claimed zero jobs" on days when all it did was titles.
            work = (
                merged
                + len(healed_cards)
                + len(collapsed)
                + len(relinked)
                + len(requeued)
                + len(bodiless_judged)
                + len(spliced)
                + len(repaired)
                + len(fm_repaired)
                + len(raised)
                + len(stale_closed)
                + uploads_swept
            )
            return BatchResult(
                handler="paper_reconcile", claimed=work, ok=work, failed=0
            )
    finally:
        conn.close()


__all__ = ["run_paper_reconcile_pass"]

"""Shared health-check SQL — the ONE liveness/backlog truth.

Extracted (`me691477` Layer 2) out of
``precis_web.routes.status`` so the web `/status` panel and the
``health_digest`` worker pass (``workers/health_digest.py``) read the
*same* backlog/freshness/activity computation instead of two
independently-maintained copies that could drift. §F (demand-materialized
elastic work) is expected to reuse this module too — "one liveness
truth", per the design doc's warning at the top of §D.

Three things live here, each a straight extraction of pre-existing SQL
(behaviour-preserving — the web panel's numbers must not change):

* :func:`compute_backlog_counts` — per-pass pending/done/failed/blocked
  counts (embed / summarize / chunk_keywords), idle-aware: a pass with
  zero eligible backlog reads "0 pending", never "stale by omission".
  This is the piece the digest's idle-vs-stuck freshness checks need
  (an empty backlog is healthy; a non-draining one is not — the
  embedded/keyworded Layer-1 checks key off ``pending``, not a bare
  timestamp).
* :func:`fetch_freshness_timestamps` — run a batch of ``(key, sql)``
  "last activity" probes on one connection, degrading a single failing
  probe to ``None`` (+ a rollback so later probes on the same
  connection still run) instead of losing the whole batch.
* :func:`activity_by_handler` — ``worker_logs`` BatchResult rows rolled
  up to ``handler -> {last_ok, last_fail}``, the registry × worker_logs
  join precedent (``precis_web/routes/factory.py::_activity``) the
  digest's Layer-2 "intended-on but silent" coherence check reuses.

Every function takes either an open ``conn`` (for a caller already
holding one — the web request-shared connection) or, for the
convenience wrapper, a ``store`` (opens its own).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FreshnessProbe:
    """One :func:`fetch_freshness_timestamps` result.

    ``ok=False`` means the probe's SQL raised (a schema surprise) — the
    caller should render/treat that as "unknown", distinct from ``ok=True,
    ts=None`` (the query ran fine and legitimately found no matching row —
    "never happened")."""

    ts: datetime | None
    ok: bool


#: Artifact ids each pass writes under — the eligibility constants (skip
#: kinds, min-chars, keywords version) are NOT duplicated here:
#: :func:`compute_backlog_counts` imports them from the worker handlers
#: that own the claim predicates, so this view can't drift from what the
#: passes actually process (gr483036 — the hand-synced copies this
#: replaced had lost ``field`` from both skip lists, so field chunks read
#: pending-forever in the watchdog).
_EMBED_ARTIFACT = "bge-m3"
_SUMMARIZE_ARTIFACT = "rake-lemma"


def _terminal_pass_counts(
    conn: Any,
    output_table: str,
    artifact_col: str,
    artifact: str,
    skip_kinds: tuple[str, ...],
) -> dict[str, int]:
    """pending/done/failed for a pass that writes one artifact row per chunk
    (embed, summarize). A full ``chunks`` scan: read it through
    :func:`compute_backlog_counts`, which parks it hourly."""
    sql = f"""
        SELECT count(*) FILTER (WHERE elig)                   AS total,
               count(*) FILTER (WHERE elig AND st = 'ok')     AS done,
               count(*) FILTER (WHERE elig AND st = 'failed') AS failed
          FROM (
            SELECT
                (c.chunk_kind <> ALL(%(skip)s)
                 AND (c.meta->>'no_index') IS DISTINCT FROM 'true') AS elig,
                (SELECT o.status
                   FROM {output_table} o
                  WHERE o.chunk_id = c.chunk_id
                    AND o.{artifact_col} = %(artifact)s
                    AND (o.status = 'failed'
                         OR o.content_sha IS NOT DISTINCT FROM c.content_sha)
                  LIMIT 1) AS st
              FROM chunks c
          ) t
    """
    r = conn.execute(sql, {"skip": list(skip_kinds), "artifact": artifact}).fetchone()
    total, done, failed = int(r[0]), int(r[1]), int(r[2])
    return {"pending": total - done - failed, "done": done, "failed": failed}


def _keywords_counts(conn: Any) -> dict[str, int]:
    """pending/blocked/done for ``chunk_keywords``. A full ``chunks`` scan,
    parked hourly like :func:`_terminal_pass_counts`.

    ``pending`` is the whole emb-ready claimable queue — but it splits
    in two, and the halves have different health contracts (gr796455):

    * ``pending_fresh`` — ``keywords IS NULL``: chunks never labelled.
      The backlog the watchdog's drain budget governs; fresh ingests
      are expected to get keywords promptly.
    * ``pending_stale`` — keywords exist but the version or
      ``content_sha`` drifted: the paced tier-3 re-derive. A
      ``KEYWORDS_VERSION`` bump re-queues the entire labelled corpus
      here, and the gr664574 ruling runs that re-derive as a
      deliberately months-long background burn — an ETA no drain
      budget could ever meet. The watchdog checks it keeps moving,
      not that it empties on the fresh queue's clock.
    """
    from precis.workers.chunk_keywords import (
        KEYWORDS_VERSION,
        MIN_CHUNK_CHARS,
        SKIP_KINDS,
    )

    r = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE elig)                              AS total,
            count(*) FILTER (WHERE elig AND NOT pend)                 AS done,
            count(*) FILTER (WHERE elig AND pend AND emb_ready)       AS pending,
            count(*) FILTER (WHERE elig AND fresh AND emb_ready)      AS fresh,
            count(*) FILTER (WHERE elig AND stale AND emb_ready)      AS stale,
            count(*) FILTER (WHERE elig AND pend AND NOT emb_ready)   AS blocked
          FROM (
            SELECT
                (c.chunk_kind <> ALL(%(skip)s)
                 AND length(c.text) >= %(minlen)s
                 AND (c.meta->>'no_index') IS DISTINCT FROM 'true') AS elig,
                EXISTS (
                       SELECT 1 FROM chunk_embeddings ce
                        WHERE ce.chunk_id = c.chunk_id
                          AND ce.embedder = %(emb)s
                          AND ce.status = 'ok'
                          AND ce.vector IS NOT NULL
                          AND ce.content_sha
                              IS NOT DISTINCT FROM c.content_sha) AS emb_ready,
                (c.keywords IS NULL) AS fresh,
                (c.keywords IS NOT NULL
                 AND ((c.keywords_meta->>'version') IS DISTINCT FROM %(kv)s
                      OR (c.keywords_meta->>'content_sha')
                         IS DISTINCT FROM c.content_sha)) AS stale,
                (c.keywords IS NULL
                 OR (c.keywords_meta->>'version') IS DISTINCT FROM %(kv)s
                 OR (c.keywords_meta->>'content_sha')
                     IS DISTINCT FROM c.content_sha) AS pend
              FROM chunks c
          ) t
        """,
        {
            "skip": list(SKIP_KINDS),
            "minlen": MIN_CHUNK_CHARS,
            "emb": _EMBED_ARTIFACT,
            "kv": KEYWORDS_VERSION,
        },
    ).fetchone()
    done, pending = int(r[1]), int(r[2])
    pending_fresh, pending_stale, blocked = int(r[3]), int(r[4]), int(r[5])
    return {
        "pending": pending,
        "pending_fresh": pending_fresh,
        "pending_stale": pending_stale,
        "blocked": blocked,
        "done": done,
        "failed": 0,
    }


def compute_backlog_counts(conn: Any, pool: Any) -> dict[str, dict[str, Any]]:
    """Per-pass backlog counts on an already-open ``conn``.

    Same three-way (pending/done/failed) plus ``chunk_keywords``' extra
    ``blocked`` and ``pending_fresh``/``pending_stale`` splits as the
    original ``/status`` panel query — see the module docstring. The
    counts are full ``chunks`` scans, so each is
    served from :mod:`precis.backlog_cache` (recounted at most hourly, on
    its own connection from ``pool``) and its row carries ``counted_at``;
    ``last_ts`` stays live on ``conn``. A failed count reads
    ``pending=-1`` (so the caller sees the panel/check didn't lie); a
    failed ``last_ts`` probe rolls ``conn`` back so later sections on it
    still run.
    """
    # Backlog eligibility mirrors the worker *claim* predicates — import
    # them from the handlers themselves (the ONE truth) rather than
    # restating them: the module-top copies this replaced had drifted
    # (gr483036). Import here, not at module top — same dependency-light
    # discipline as ``registry_title_mismatch``'s ingest import below.
    from precis import backlog_cache
    from precis.workers.embed import EmbedHandler
    from precis.workers.summarize import RakeLemmaHandler

    counters: dict[str, Callable[[Any], dict[str, int]]] = {
        "embed": lambda c: _terminal_pass_counts(
            c,
            "chunk_embeddings",
            "embedder",
            _EMBED_ARTIFACT,
            EmbedHandler.skip_chunk_kinds,
        ),
        "summarize": lambda c: _terminal_pass_counts(
            c,
            "chunk_summaries",
            "summarizer",
            _SUMMARIZE_ARTIFACT,
            RakeLemmaHandler.skip_chunk_kinds,
        ),
        "chunk_keywords": _keywords_counts,
    }
    rows: dict[str, dict[str, Any]] = {}
    for label, compute in counters.items():
        try:
            cache_key = (
                "status:chunk_keywords:split"
                if label == "chunk_keywords"
                else f"status:{label}"
            )
            hit = backlog_cache.cached_count(pool, cache_key, compute, conn=conn)
            rows[label] = {**hit.value, "counted_at": hit.counted_at}
        except Exception:
            log.exception("health_checks: backlog query for %s failed", label)
            rows[label] = {"pending": -1, "done": 0, "failed": 0}

    for pass_name in rows:
        try:
            if pass_name == "embed":
                # gr204324: embed dispatches via embed_batch -> job_inproc
                # since the dispatch refactor, so it never logs a
                # `worker_logs.payload->>'handler'` row split-part-matching
                # 'embed' — the generic join below can never match and the
                # check reads "last batch never" forever even while the pass
                # is actively draining. `chunk_embeddings.created_at` is the
                # truthful write-time signal instead of a proxy through a
                # logging path this pass doesn't use.
                row = conn.execute(
                    "SELECT max(created_at) FROM chunk_embeddings"
                ).fetchone()
            elif pass_name == "chunk_keywords":
                row = conn.execute(
                    """
                    SELECT max(ts) FILTER (WHERE (payload->>'ok')::int > 0),
                           max(ts) FILTER (WHERE (payload->>'fresh_ok')::int > 0),
                           max(ts) FILTER (WHERE (payload->>'rederive_ok')::int > 0)
                      FROM worker_logs
                     WHERE pass = 'runner'
                       AND ts > now() - interval '6 hours'
                       AND split_part(payload->>'handler', ':', 1) = 'chunk_keywords'
                    """
                ).fetchone()
                if row:
                    rows[pass_name].update(
                        fresh_last_ts=row[1], rederive_last_ts=row[2]
                    )
            else:
                row = conn.execute(
                    """
                    SELECT ts FROM worker_logs
                     WHERE pass = 'runner'
                       AND ts > now() - interval '6 hours'
                       AND COALESCE((payload->>'ok')::int, 0) > 0
                       AND split_part(payload->>'handler', ':', 1) = %s
                     ORDER BY ts DESC
                     LIMIT 1
                    """,
                    (pass_name,),
                ).fetchone()
            if row and row[0] is not None:
                rows[pass_name]["last_ts"] = row[0]
        except Exception:
            log.exception(
                "health_checks: backlog last-done query for %s failed", pass_name
            )
            try:
                conn.rollback()
            except Exception:
                log.exception("health_checks: rollback after last-done query failed")

    return rows


def backlog_counts(store: Any) -> dict[str, dict[str, Any]]:
    """:func:`compute_backlog_counts` over a fresh connection of its own."""
    with store.pool.connection() as conn:
        return compute_backlog_counts(conn, store.pool)


def embed_backlog_rates(conn: Any, *, window_hours: float) -> dict[str, int] | None:
    """Embed-queue drain vs inflow over the last ``window_hours``.

    ``{"drained": N, "inflow": M}`` — rows inserted into
    ``chunk_embeddings`` for the default embedder vs eligible chunks
    created, each in the window. This is what the digest's
    ``discovery/embed`` check needs to tell "writes are happening" (a
    fresh ``last_ts``) apart from "the backlog is actually shrinking"
    (gr506753: steady 2000-chunk jobs kept ``last_ts`` minutes-fresh while
    inflow outpaced them 2:1 and the backlog doubled — the old check's
    recency test read that as "draining").

    Two windowed counts (sequential scans — no index covers either
    ``created_at``); cheap enough at the digest's cadence, run only when
    the check is in its ambiguous "pending>0, writes fresh" state anyway.
    Returns ``None`` on any error (degrade to the caller's prior verdict —
    a broken probe must not become a false alert), after a rollback so
    later sections on the shared connection still run.
    """
    from precis.workers.embed import _default_embedder_name

    try:
        model_name = _default_embedder_name(conn)
        if model_name is None:
            return {"drained": 0, "inflow": 0}
        window = f"{window_hours} hours"
        drained = conn.execute(
            "SELECT count(*) FROM chunk_embeddings "
            "WHERE embedder = %s AND created_at > now() - %s::interval",
            (model_name, window),
        ).fetchone()
        inflow = conn.execute(
            "SELECT count(*) FROM chunks c "
            "WHERE c.created_at > now() - %s::interval "
            "AND c.chunk_kind <> ALL(%s) "
            "AND (c.meta->>'no_index') IS DISTINCT FROM 'true'",
            (window, list(_embed_skip_kinds())),
        ).fetchone()
        return {
            "drained": int(drained[0]) if drained else 0,
            "inflow": int(inflow[0]) if inflow else 0,
        }
    except Exception:
        log.exception("health_checks: embed backlog rate probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_checks: rollback after rate probe failed")
        return None


def _embed_skip_kinds() -> tuple[str, ...]:
    """``EmbedHandler.skip_chunk_kinds`` behind a function-local import —
    same dependency-light discipline as :func:`compute_backlog_counts`."""
    from precis.workers.embed import EmbedHandler

    return EmbedHandler.skip_chunk_kinds


def keywords_backlog_rates(conn: Any, *, window_hours: float) -> dict[str, int] | None:
    """First-keyword drain and emb-ready inflow over the same window.

    Drain counts committed KeyBERT writes to previously unlabelled
    chunks. Legacy batches lack queue attribution and supply no evidence.
    Inflow counts eligible chunks whose current embedding arrived while
    they were unlabelled, including chunks since drained in this window.
    The first-write timestamp survives re-derives so neither drain nor
    later embedding refreshes count as new arrivals.

    Returns ``None`` on probe failure after rolling back the connection.
    """
    from precis.workers.chunk_keywords import MIN_CHUNK_CHARS, SKIP_KINDS

    try:
        window = f"{window_hours} hours"
        drained = conn.execute(
            "SELECT COALESCE(SUM((payload->>'fresh_ok')::int), 0) "
            "FROM worker_logs "
            "WHERE pass = 'runner' "
            "AND split_part(payload->>'handler', ':', 1) = 'chunk_keywords' "
            "AND ts > now() - %s::interval "
            "AND payload->>'fresh_ok' ~ '^[0-9]+$'",
            (window,),
        ).fetchone()
        inflow = conn.execute(
            "SELECT count(*) "
            "FROM chunk_embeddings ce "
            "JOIN chunks c ON c.chunk_id = ce.chunk_id "
            "WHERE ce.embedder = %s "
            "AND ce.status = 'ok' "
            "AND ce.vector IS NOT NULL "
            "AND (c.keywords IS NULL OR "
            "     (c.keywords_meta->>'first_keyworded_at')::timestamptz "
            "         >= ce.created_at) "
            "AND ce.content_sha IS NOT DISTINCT FROM c.content_sha "
            "AND ce.created_at > now() - %s::interval "
            "AND c.chunk_kind <> ALL(%s) "
            "AND length(c.text) >= %s "
            "AND (c.meta->>'no_index') IS DISTINCT FROM 'true'",
            (_EMBED_ARTIFACT, window, list(SKIP_KINDS), MIN_CHUNK_CHARS),
        ).fetchone()
        return {
            "drained": int(drained[0]) if drained else 0,
            "inflow": int(inflow[0]) if inflow else 0,
        }
    except Exception:
        log.exception("health_checks: keywords backlog rate probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_checks: rollback after rate probe failed")
        return None


#: How many drifted ref_ids :func:`paper_authors_drift` surfaces as
#: examples — enough to spot-check without a second query.
_PAPER_AUTHORS_DRIFT_EXAMPLES = 5


def paper_authors_drift(conn: Any) -> dict[str, Any]:
    """Papers whose ``refs.authors`` jsonb length disagrees with their
    ``paper_authors`` row count (precis.utils.authors module docstring).

    ``paper_authors`` is the source of truth; every sanctioned writer
    goes through ``store.set_paper_authors``, which regenerates
    ``refs.authors`` from the table in the same transaction — so any
    drift means something wrote ``refs.authors`` directly (an ad hoc SQL
    edit, a call site that bypassed the choke point). ``count=0`` is
    healthy. Logs a warning (with up to
    :data:`_PAPER_AUTHORS_DRIFT_EXAMPLES` example ref_ids) when it isn't.

    Returns ``{"count": int, "examples": [ref_id, ...]}``. On a query
    error, degrades to ``{"count": -1, "examples": []}`` (mirrors
    :func:`compute_backlog_counts`'s "didn't lie" convention) and rolls
    back so a caller running more checks on the same connection isn't
    poisoned.
    """
    try:
        rows = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'paper' AND r.retired_at IS NULL
               AND coalesce(jsonb_array_length(r.authors), 0) <>
                   (SELECT count(*) FROM paper_authors pa
                     WHERE pa.ref_id = r.ref_id)
             ORDER BY r.ref_id
            """
        ).fetchall()
    except Exception:
        log.exception("health_checks: paper_authors drift query failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_checks: rollback after drift query failed")
        return {"count": -1, "examples": []}

    ref_ids = [int(r[0]) for r in rows]
    examples = ref_ids[:_PAPER_AUTHORS_DRIFT_EXAMPLES]
    if ref_ids:
        log.warning(
            "health_checks: %d paper(s) have refs.authors/paper_authors drift "
            "(e.g. %s)",
            len(ref_ids),
            ", ".join(f"pa{rid}" for rid in examples),
        )
    return {"count": len(ref_ids), "examples": examples}


def paper_authors_drift_check(store: Any) -> dict[str, Any]:
    """:func:`paper_authors_drift` over a fresh connection of its own."""
    with store.pool.connection() as conn:
        return paper_authors_drift(conn)


#: Bound on :func:`registry_title_mismatch`'s scan — most-recent live
#: papers only, so it stays a cheap one-join query even on a large corpus.
_TITLE_MISMATCH_SAMPLE = 2000

#: Same abstain floor as the ingest-time guard
#: (``precis.ingest.metadata_resolve._MIN_CHUNK_TOKENS``) — a chunk 0 this
#: short can't corroborate OR refute a title either way.
_TITLE_MISMATCH_MIN_CHUNK_TOKENS = 8


def registry_title_mismatch(conn: Any) -> dict[str, Any]:
    """Live papers (most-recent :data:`_TITLE_MISMATCH_SAMPLE`) whose
    registry title shares zero distinctive tokens with their own chunk
    ``ord=0`` text — the same
    :func:`~precis.ingest.verify_metadata.title_overlap` test the
    ingest-time guard (gr353804) uses, run here as a retrospective corpus
    scan so papers ingested before the guard existed still surface.

    Returns ``{"n_sampled", "n_mismatch", "n_tagged"}``: ``n_mismatch /
    n_sampled`` is the scan's ratio over the bounded window; ``n_tagged``
    is the *un*-bounded count of live papers already carrying the guard's
    own ``paper-meta:title-mismatch`` tag (a caught-at-ingest subset,
    typically much smaller — only papers ingested since the guard
    shipped). Degrades to ``{"n_sampled": -1, "n_mismatch": 0, "n_tagged":
    -1}`` on a query error (mirrors :func:`paper_authors_drift`'s "didn't
    lie" convention), rolling back so a caller running more checks on the
    same connection isn't poisoned.
    """
    # Import here, not at module top: precis.ingest is a much heavier
    # package (Marker, pdf2doi, etc. transitively) than this otherwise
    # dependency-light "one liveness truth" module wants to always pay for.
    from precis.ingest.verify_metadata import content_tokens, title_overlap

    try:
        rows = conn.execute(
            """
            SELECT p.title, c.text
              FROM (SELECT ref_id, title FROM refs
                     WHERE kind = 'paper' AND retired_at IS NULL
                     ORDER BY ref_id DESC
                     LIMIT %(limit)s) p
              LEFT JOIN chunks c ON c.ref_id = p.ref_id AND c.ord = 0
            """,
            {"limit": _TITLE_MISMATCH_SAMPLE},
        ).fetchall()
    except Exception:
        log.exception("health_checks: registry_title_mismatch scan failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_checks: rollback after title-mismatch scan failed")
        return {"n_sampled": -1, "n_mismatch": 0, "n_tagged": -1}

    n_sampled = len(rows)
    n_mismatch = sum(
        1
        for title, text in rows
        if title
        and text
        and len(content_tokens(text)) >= _TITLE_MISMATCH_MIN_CHUNK_TOKENS
        and title_overlap(title, text) == 0
    )

    try:
        tagged_row = conn.execute(
            """
            SELECT count(*)::int FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'paper' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value = 'paper-meta:title-mismatch'
            """
        ).fetchone()
        n_tagged = int(tagged_row[0]) if tagged_row else 0
    except Exception:
        log.exception("health_checks: title-mismatch tag count failed")
        try:
            conn.rollback()
        except Exception:
            log.exception(
                "health_checks: rollback after title-mismatch tag count failed"
            )
        n_tagged = -1

    return {"n_sampled": n_sampled, "n_mismatch": n_mismatch, "n_tagged": n_tagged}


def registry_title_mismatch_check(store: Any) -> dict[str, Any]:
    """:func:`registry_title_mismatch` over a fresh connection of its own."""
    with store.pool.connection() as conn:
        return registry_title_mismatch(conn)


def fetch_freshness_timestamps(
    conn: Any, signals: Iterable[tuple[str, str]]
) -> dict[str, FreshnessProbe]:
    """Run each ``(key, sql)`` "last activity" probe on ``conn``.

    ``sql`` must be a single-row, single-column query returning a
    (possibly ``NULL``) timestamp. A probe that raises degrades to
    :class:`FreshnessProbe`\\ ``(ts=None, ok=False)`` for that key — plus a
    rollback so a schema surprise on one probe doesn't abort the shared
    connection for the rest of the batch (the ``/status`` "Liveness" panel
    and ``health_digest``'s curated freshness checks share this: one bad
    query degrades to "unknown" for *that* row, not a dropped panel / a
    false alarm).
    """
    out: dict[str, FreshnessProbe] = {}
    for key, sql in signals:
        try:
            row = conn.execute(sql).fetchone()
            out[key] = FreshnessProbe(ts=row[0] if row else None, ok=True)
        except Exception:
            log.exception("health_checks: freshness probe %s failed", key)
            try:
                conn.rollback()
            except Exception:
                log.exception("health_checks: rollback after freshness probe failed")
            out[key] = FreshnessProbe(ts=None, ok=False)
    return out


def activity_by_handler(
    store: Any, *, window_hours: float = 24 * 7
) -> dict[str, dict[str, Any]]:
    """``handler -> {last_ok, last_fail, last_seen}`` from ``worker_logs``
    BatchResult rows.

    Keyed by the ``payload.handler`` string (a pass's ``BatchResult.handler``
    — not the logger-derived ``pass`` column, which is ``'runner'`` for
    every ref-pass/handler routed through ``workers/runner.py::run_loop``),
    so callers look it up via ``ServiceSpec.log_handler``. Extracted from
    ``precis_web/routes/factory.py::_activity`` (the ``/status`` "Services"
    tab's registry × worker_logs join) so the digest's Layer-2
    "intended-on but silent" coherence check reads the exact same
    last-activity truth the web console shows, just over a shorter window
    (24h) than the console's default 7 days. Degrades to ``{}`` on any
    surprise — never raises.

    ``last_ok``/``last_fail`` are FILTERed on ``ok > 0`` / ``failed > 0`` —
    the web panel's two colour-coded columns. ``last_seen`` is the
    **unfiltered** max ``ts`` for the handler in the window, so a pass that
    ran the whole window claiming 0 rows every cycle (healthy idle — every
    ``run_loop`` iteration logs a row regardless of ``claimed``, see
    ``workers/runner.py``) still shows *some* activity: without it, Layer-2
    read "no last_ok and no last_fail" as "never ran" and flagged an
    idle-but-alive pass as silent (violates the idle-vs-stuck gate).
    """
    try:
        with store.pool.connection() as conn:
            cur = conn.execute(
                "SELECT payload->>'handler' AS h, "
                "  MAX(ts) FILTER ("
                "    WHERE payload->>'ok' ~ '^[0-9]+$' "
                "      AND (payload->>'ok')::int > 0) AS last_ok, "
                "  MAX(ts) FILTER ("
                "    WHERE payload->>'failed' ~ '^[0-9]+$' "
                "      AND (payload->>'failed')::int > 0) AS last_fail, "
                "  MAX(ts) AS last_seen "
                "FROM worker_logs "
                "WHERE payload ? 'handler' "
                "  AND ts > now() - (%(hrs)s || ' hours')::interval "
                "GROUP BY payload->>'handler'",
                {"hrs": window_hours},
            )
            rows = cur.fetchall()
    except Exception:
        log.warning("health_checks: worker_logs activity read failed", exc_info=True)
        return {}
    return {
        h: {"last_ok": ok, "last_fail": fail, "last_seen": seen}
        for h, ok, fail, seen in rows
    }


def liveness_by_handler(
    store: Any, handlers: Iterable[str], *, window_hours: float
) -> dict[str, dict[str, Any]]:
    """``handler -> {last_ok, last_fail, last_seen}`` — the
    :func:`activity_by_handler` rollup, scoped to a name list.

    Row attribution is wider than ``activity_by_handler``'s: a row counts
    for a name by ``payload->>'handler'`` (the minted BatchResult shape)
    or, payload-free, by its ``pass`` column — a cadence-fired pass's own
    module-logger cycle summary (``gripe_autoclose``'s ``claimed=0 ok=0
    failed=0 pending=0 skipped=0``, logged with no ``extra={'payload':
    …}``) still proves the pass ran (gr557268). Grouping is
    ``COALESCE(payload->>'handler', pass)`` so the minted identity wins
    when both exist; ``last_seen`` counts either attribution while
    ``last_ok``/``last_fail`` stay minted-payload FILTERs (outcome counts
    are a separate health signal, not liveness).

    The name scoping is the cost contract, not just tidiness:
    ``= ANY(names)`` equalities keep the probe inside the
    ``worker_logs_pass_ts_idx`` / ``worker_logs_handler_ts_idx`` bitmap
    scans bounded by the window — the ``payload ? 'handler'`` conjunct on
    the handler arm implies the partial index's predicate so the planner
    picks the BitmapOr, and an unscoped ``pass IS NOT NULL`` clause on
    this query turned the console's 7-day rollup into a seq scan of the
    whole table. Built for ``health_digest``'s Layer-2 "intended-on but
    silent" check, which only ever needs the enabled registry
    ``log_handler`` names; the /status console keeps
    :func:`activity_by_handler`. Empty ``handlers`` short-circuits to
    ``{}``. Degrades to ``{}`` on any surprise — never raises.
    """
    names = [str(h) for h in handlers]
    if not names:
        return {}
    try:
        with store.pool.connection() as conn:
            # ``payload ? 'handler'`` rides alongside the equality so the
            # handler arm implies ``worker_logs_handler_ts_idx``'s
            # partial predicate (``ON worker_logs (ts) WHERE payload ?
            # 'handler'``, migration 0124) — without it the planner falls
            # to a ts-only bitmap scan instead of the BitmapOr over the
            # handler and pass indexes.
            cur = conn.execute(
                "SELECT COALESCE(payload->>'handler', pass) AS h, "
                "  MAX(ts) FILTER ("
                "    WHERE payload->>'ok' ~ '^[0-9]+$' "
                "      AND (payload->>'ok')::int > 0) AS last_ok, "
                "  MAX(ts) FILTER ("
                "    WHERE payload->>'failed' ~ '^[0-9]+$' "
                "      AND (payload->>'failed')::int > 0) AS last_fail, "
                "  MAX(ts) AS last_seen "
                "FROM worker_logs "
                "WHERE ((payload ? 'handler' "
                "      AND payload->>'handler' = ANY(%(names)s)) "
                "    OR pass = ANY(%(names)s)) "
                "  AND ts > now() - (%(hrs)s || ' hours')::interval "
                "GROUP BY COALESCE(payload->>'handler', pass)",
                {"names": names, "hrs": window_hours},
            )
            rows = cur.fetchall()
    except Exception:
        log.warning("health_checks: worker_logs liveness read failed", exc_info=True)
        return {}
    return {
        h: {"last_ok": ok, "last_fail": fail, "last_seen": seen}
        for h, ok, fail, seen in rows
        if h
    }


@dataclass(frozen=True, slots=True)
class LoopUtilisation:
    """One ``(host, process)`` worker loop's pass-time split over a window.

    ``busy_s`` is time spent in passes that claimed work, ``poll_s`` in
    passes that claimed nothing; ``passes`` counts logged passes.
    """

    host: str
    process: str
    busy_s: float
    poll_s: float
    passes: int
    window_s: int

    @property
    def busy_frac(self) -> float:
        return self.busy_s / self.window_s if self.window_s else 0.0

    @property
    def poll_frac(self) -> float:
        return self.poll_s / self.window_s if self.window_s else 0.0


def loop_utilisation(conn: Any, *, window_s: int = 3600) -> list[LoopUtilisation]:
    """Per-``(host, process)`` busy/poll seconds from ``worker_logs`` pass rows.

    Reads the ``duration_ms`` ``workers/runner.py::run_loop`` adds to each
    per-pass payload; rows from older worker builds (no ``duration_ms``) are
    ignored, so a host that hasn't picked up that build is simply absent.
    """
    rows = conn.execute(
        "SELECT host, process, "
        "  COALESCE(SUM((payload->>'duration_ms')::bigint) FILTER ("
        "    WHERE COALESCE((payload->>'claimed')::int, 0) > 0), 0), "
        "  COALESCE(SUM((payload->>'duration_ms')::bigint) FILTER ("
        "    WHERE COALESCE((payload->>'claimed')::int, 0) = 0), 0), "
        "  count(*) "
        "FROM worker_logs "
        "WHERE ts >= now() - make_interval(secs => %(w)s) "
        "  AND payload ? 'handler' AND payload ? 'duration_ms' "
        "GROUP BY host, process ORDER BY host, process",
        {"w": window_s},
    ).fetchall()
    return [
        LoopUtilisation(
            host=h,
            process=p,
            busy_s=float(busy) / 1000.0,
            poll_s=float(poll) / 1000.0,
            passes=int(n),
            window_s=window_s,
        )
        for h, p, busy, poll, n in rows
    ]


@dataclass(frozen=True, slots=True)
class IdleLane:
    """A job executor with old queued work and no recent claim."""

    executor: str
    queued: int
    oldest_queued_minutes: int
    #: Of ``queued``, jobs whose parent todo carries an open pause tag
    #: (``child-failed:``, ``halt``, …) while NOT terminal: the
    #: ``parent_not_paused`` claim gate skips them, so an idle lane beside
    #: them is not a dead lane (gr497891). Terminal parents are exempt —
    #: a finished todo's stale tags don't block the claim (gr575883), so
    #: its jobs don't count here either.
    behind_paused_parent: int = 0

    @property
    def all_paused(self) -> bool:
        """Every queued job sits behind a paused parent: the lane has no
        claimable work, so "idle" is the wrong word for it."""
        return self.queued > 0 and self.behind_paused_parent >= self.queued


#: Executor owned by ``workers/nursery.py::_detect_dispatch_stalls``.
_IDLE_LANE_EXEMPT_EXECUTORS = ("claude_inproc",)


def idle_lanes(
    conn: Any, *, queued_min_minutes: int = 30, window_s: int = 3600
) -> list[IdleLane]:
    """Job executors with queued work older than ``queued_min_minutes`` but
    no job started in ``window_s`` and none currently running.

    Queue age is measured from the current ``STATUS:queued`` tag's
    ``ref_tags.created_at`` — the same "queued since" the claim ordering
    (``executors/_common.py::claim_executor_jobs``) sorts by — NOT the
    ref's ``created_at``. A status replace is DELETE+INSERT, so a parked
    job (coordinator ``Yield``, or ``ctx.defer``'s ``waiting_time`` +
    ``meta.wake_when`` under gr482938) that the ``wake_runner`` re-queues
    when its wake fires starts that clock fresh every cycle: its mint
    date can be weeks old while it has been *claimable and unclaimed*
    for only the minutes between wake and next claim (gr483799 —
    quest_tick jo463449 read as 10.8-day-old queued work while cycling
    through the quota taper roughly every half hour). A woken job nobody
    claims still ages past ``queued_min_minutes`` and trips the check.

    ``claude_inproc`` is excluded: ``workers/nursery.py``'s
    ``_detect_dispatch_stalls`` already owns that lane. Only live
    (``retired_at IS NULL``) job refs count.
    """
    # Start from the queued jobs (reached through the STATUS:queued tag, not
    # a scan of every job ref) and only then probe each candidate executor
    # for a running or recently started job. The probes stop at the first
    # hit, so the expensive no-match walk only happens when a lane really is
    # idle beside its queue.
    from precis.store._todo_sql import parent_gate_exclusion_sql
    from precis.todo import TERMINAL_TODO_STATUSES
    from precis.workers.executors._common import CLAIMABLE

    rows = conn.execute(
        f"""
        WITH q AS (
          SELECT r.meta->>'executor' AS executor,
                 count(*)::int        AS queued,
                 count(*) FILTER (WHERE {parent_gate_exclusion_sql("r")})::int
                                      AS paused,
                 min(rt.created_at)   AS oldest
            FROM refs r
            JOIN ref_tags rt ON rt.ref_id = r.ref_id
            JOIN tags t ON t.tag_id = rt.tag_id
           WHERE r.kind = 'job' AND r.retired_at IS NULL
             AND t.namespace = 'STATUS' AND t.value = ANY(%s)
             AND r.meta->>'executor' IS NOT NULL
             AND r.meta->>'executor' <> ALL(%s)
           GROUP BY 1
          HAVING min(rt.created_at) < now() - make_interval(mins => %s)
        )
        SELECT q.executor, q.queued,
               floor(extract(epoch FROM now() - q.oldest) / 60)::int,
               q.paused
          FROM q
         WHERE NOT EXISTS (
                 SELECT 1 FROM refs r
                   JOIN ref_tags rt ON rt.ref_id = r.ref_id
                   JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE r.kind = 'job' AND r.retired_at IS NULL
                    AND t.namespace = 'STATUS' AND t.value = 'running'
                    AND r.meta->>'executor' = q.executor)
           AND NOT EXISTS (
                 SELECT 1 FROM refs r
                  WHERE r.kind = 'job' AND r.retired_at IS NULL
                    AND r.meta->>'executor' = q.executor
                    AND (r.meta->>'started_at')::timestamptz
                          >= now() - make_interval(secs => %s))
         ORDER BY q.executor
        """,
        (
            sorted(TERMINAL_TODO_STATUSES),
            list(CLAIMABLE),
            list(_IDLE_LANE_EXEMPT_EXECUTORS),
            queued_min_minutes,
            window_s,
        ),
    ).fetchall()
    return [
        IdleLane(
            executor=e,
            queued=int(q),
            oldest_queued_minutes=int(m),
            behind_paused_parent=int(p),
        )
        for e, q, m, p in rows
    ]


@dataclass(frozen=True, slots=True)
class ToolLatency:
    """One ``(verb, kind)`` pair's ``tool_calls`` latency over a window.

    ``kind`` is ``'-'`` when the caller omitted ``kind=``. The ``baseline_*``
    fields are the trailing window before it (zero calls / ``None`` when
    :func:`tool_latency` ran without a baseline).
    """

    verb: str
    kind: str
    calls: int
    p50_ms: int
    p95_ms: int
    errors: int
    #: The second-slowest call in the window (``None`` with one call). A
    #: check needs this over its line too, so one cold call cannot carry
    #: a p95 on its own.
    second_slowest_ms: int | None = None
    baseline_calls: int = 0
    baseline_p95_ms: int | None = None

    @property
    def budget_ms(self) -> int:
        return tool_latency_budget_ms(self.verb, self.kind)


#: Default p95 budget for one verb/kind over an hour (gr479849). Measured
#: 2026-10-15 on prod over 7 days of hourly buckets with >= 10 calls: a
#: local-DB pair breached 15 s in 7 of ~1100 pair-hours (get/skill,
#: search/memory, search/gripe, search/todo, put/finding, get/python,
#: delete/draft), while normal hours sit under 1 s.
TOOL_LATENCY_BUDGET_MS = 15_000

#: Per-pair overrides, keyed ``"verb/kind"`` or bare ``"kind"`` (any verb);
#: ``verb/kind`` wins. Only kinds whose call waits on an outside service
#: or a long LLM run: their 30-day prod p95 is the evidence (2026-10-15:
#: perplexity-research 398 s, perplexity-reasoning 113 s, get/web 51 s,
#: get/semanticscholar 38 s, search/websearch 27 s). Draft writes re-render
#: the whole draft: put/draft 164 s and edit/draft 375 s 30-day p95.
TOOL_LATENCY_BUDGET_OVERRIDES_MS: dict[str, int] = {
    "put/draft": 400_000,
    "edit/draft": 400_000,
    "perplexity-research": 600_000,
    "perplexity-reasoning": 180_000,
    "web": 90_000,
    "websearch": 60_000,
    "semanticscholar": 60_000,
    "youtube": 120_000,
}

#: Fewer calls than this in the window and the p95 is one call's time,
#: so neither the budget check nor the regression check judges the pair.
#: Between 10 and 19 calls one outlier still sets the p95, which is why
#: the checks also need :attr:`ToolLatency.second_slowest_ms` over the
#: line: r37's first eval flagged get/skill p95 16.9 s (n=12) from a
#: single 36 s precis-status call 40 s after a server restart.
TOOL_LATENCY_MIN_CALLS = 10


def tool_latency_budget_ms(verb: str, kind: str) -> int:
    """The p95 budget for ``verb/kind``: override, then kind, then default."""
    o = TOOL_LATENCY_BUDGET_OVERRIDES_MS
    return o.get(f"{verb}/{kind}", o.get(kind, TOOL_LATENCY_BUDGET_MS))


def tool_latency(
    conn: Any, *, window_s: int = 3600, baseline_s: int = 0
) -> list[ToolLatency]:
    """p50/p95 per ``(verb, kind)`` from the durable ``tool_calls`` ledger,
    slowest p95 first — one indexed scan, the same for every process.

    ``latency_ms`` is the ``dispatch`` run time; it leaves out the MCP
    server's semaphore queue, which the ``precis.calllat`` log measured at
    0 ms across 830 calls (2026-10-15). With ``baseline_s > 0`` the same
    scan also returns each pair's p95 over the ``baseline_s`` before the
    window. Pairs with no call in the window are omitted.
    """
    rows = conn.execute(
        """
        SELECT verb, coalesce(kind, '-'),
               count(*) FILTER (WHERE cur),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)
                 FILTER (WHERE cur),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                 FILTER (WHERE cur),
               count(*) FILTER (WHERE cur AND outcome <> 'ok'),
               (array_agg(latency_ms ORDER BY latency_ms DESC)
                 FILTER (WHERE cur))[2],
               count(*) FILTER (WHERE NOT cur),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                 FILTER (WHERE NOT cur)
          FROM (SELECT verb, kind, latency_ms, outcome,
                       ts >= now() - make_interval(secs => %(w)s) AS cur
                  FROM tool_calls
                 WHERE ts >= now() - make_interval(secs => %(w)s + %(b)s)
                   AND latency_ms IS NOT NULL) t
         GROUP BY 1, 2
        HAVING count(*) FILTER (WHERE cur) > 0
         ORDER BY 5 DESC, 1, 2
        """,
        {"w": window_s, "b": baseline_s},
    ).fetchall()
    return [
        ToolLatency(
            verb=v,
            kind=k,
            calls=int(n),
            p50_ms=round(p50),
            p95_ms=round(p95),
            errors=int(e),
            second_slowest_ms=None if s2 is None else int(s2),
            baseline_calls=int(bn),
            baseline_p95_ms=None if bp95 is None else round(bp95),
        )
        for v, k, n, p50, p95, e, s2, bn, bp95 in rows
    ]


@dataclass(frozen=True, slots=True)
class EndpointLatency:
    """One serving endpoint's slice of a ``(verb, kind)`` pair's window.

    ``label`` is the serving endpoint taken off the server-minted
    ``tool_calls.session_id`` — ``[wt-<tree>-][slice-td<id>-]<host>``
    (minted in :mod:`precis.tool_ledger`; the per-session
    ``-pid-uuid``/``-st:…`` suffix is cut), so it names which serving
    process answered. ``'inproc'`` when the call carried no bound MCP
    session (CLI / in-process dispatch). Deliberately not
    ``tool_calls.client``: that is the caller's self-declared name — it
    identifies the client, not the endpoint that served the call.
    """

    label: str
    calls: int
    p95_ms: int


def tool_latency_by_endpoint(
    conn: Any, verb: str, kind: str, *, window_s: int = 3600
) -> list[EndpointLatency]:
    """Per-serving-endpoint p95 for one ``verb/kind`` pair over
    ``window_s``, slowest first — the first half of the call-log
    localization a latency finding needs (gr714018, gr728789): slow on
    ONE endpoint points at that serving process or host; slow on every
    endpoint points at the pair's own handler path or a resource they
    all share. ``kind`` is matched the way :func:`tool_latency` groups
    it: ``NULL`` and ``'-'`` are the same bucket."""
    rows = conn.execute(
        """
        SELECT CASE
                 WHEN session_id IS NULL THEN 'inproc'
                 ELSE regexp_replace(
                        session_id, '(-st:.*|-[0-9]+-[^-]+)$', '')
               END,
               count(*),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
          FROM tool_calls
         WHERE ts >= now() - make_interval(secs => %(w)s)
           AND verb = %(v)s
           AND coalesce(kind, '-') = %(k)s
           AND latency_ms IS NOT NULL
         GROUP BY 1
         ORDER BY 3 DESC, 1
        """,
        {"w": window_s, "v": verb, "k": kind},
    ).fetchall()
    return [
        EndpointLatency(label=str(label), calls=int(n), p95_ms=round(p95))
        for label, n, p95 in rows
    ]


@dataclass(frozen=True, slots=True)
class OverlapLatency:
    """Other pairs' calls overlapping one ``(verb, kind)`` pair's
    over-line calls — the shared-resource discriminator
    :func:`tool_latency_overlap` measures."""

    calls: int
    p95_ms: int


def tool_latency_overlap(
    conn: Any, verb: str, kind: str, *, line_ms: int, window_s: int = 3600
) -> OverlapLatency | None:
    """p95 of OTHER ``verb/kind`` pairs' calls that finished inside this
    pair's ≥``line_ms`` calls' spans over ``window_s`` — the second half
    of the localization evidence (gr728789). A ledger row's ``ts`` is
    its write time, so a call's run span approximates to
    ``ts − latency_ms .. ts``; a call whose own ``ts`` falls inside one
    ran at the same time. Concurrent traffic just as slow means the wait
    sat in a shared resource (the DB, the serving host); concurrent
    traffic fast means the pair's own handler path ran long — the
    handler-vs-shared split a per-endpoint p95 alone cannot give.
    ``None`` when no other call overlapped."""
    row = conn.execute(
        """
        WITH slow AS (
          SELECT ts, latency_ms
            FROM tool_calls
           WHERE ts >= now() - make_interval(secs => %(w)s)
             AND verb = %(v)s
             AND coalesce(kind, '-') = %(k)s
             AND latency_ms >= %(line)s
        )
        SELECT count(*),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
          FROM (SELECT DISTINCT o.call_id, o.latency_ms
                  FROM slow s
                  JOIN tool_calls o
                    ON o.ts BETWEEN
                       s.ts - s.latency_ms * interval '1 ms' AND s.ts
                   AND o.latency_ms IS NOT NULL
                   AND NOT (o.verb = %(v)s
                            AND coalesce(o.kind, '-') = %(k)s)) t
        """,
        {"w": window_s, "v": verb, "k": kind, "line": line_ms},
    ).fetchone()
    assert row is not None
    n, p95 = int(row[0]), row[1]
    if n == 0:
        return None
    return OverlapLatency(calls=n, p95_ms=round(p95))


#: Endpoint-dark probe (gr633497): the minimum gap, maximum age of its
#: start, and call/session thresholds for the preceding busy hour.
ENDPOINT_DARK_WINDOW_S = 1800
ENDPOINT_DARK_MAX_SILENCE_S = 7200
ENDPOINT_DARK_MIN_CALLS = 20
ENDPOINT_DARK_MIN_SESSIONS = 3


def endpoint_dark(
    conn: Any,
    *,
    window_s: int = ENDPOINT_DARK_WINDOW_S,
    max_silence_s: int = ENDPOINT_DARK_MAX_SILENCE_S,
    min_calls: int = ENDPOINT_DARK_MIN_CALLS,
    min_sessions: int = ENDPOINT_DARK_MIN_SESSIONS,
    as_of: datetime | None = None,
) -> list[str]:
    """MCP client labels that went silent while the ledger stayed live.

    Examine completed and ongoing gaps between calls from each MCP
    client name, ignoring its version. A gap must span at least
    ``window_s`` seconds and start within the last ``max_silence_s``
    seconds. The hour through the start must meet the call and session
    minimums, and other traffic must reach the ledger in the final
    ``window_s`` seconds of the gap.

    On 2026-11-19, two stragglers and then recovery arrived before the
    hourly evaluations. Keeping completed gaps lets the digest see
    the silence that preceded those calls.
    """
    rows = conn.execute(
        """
        WITH clock AS (
          SELECT COALESCE(%(as_of)s::timestamptz, now()) AS checked_at
        ), gaps AS (
          SELECT split_part(client, '/', 1) AS label, ts AS gap_start,
                 lead(ts, 1, checked_at) OVER (
                   PARTITION BY split_part(client, '/', 1) ORDER BY ts
                 ) AS gap_end
            FROM tool_calls
            CROSS JOIN clock
           WHERE ts >= checked_at - make_interval(secs => %(max)s)
             AND ts <= checked_at
             AND client IS NOT NULL AND session_id IS NOT NULL
        )
        SELECT DISTINCT g.label
          FROM gaps g
         WHERE g.gap_end - g.gap_start >= make_interval(secs => %(w)s)
           AND (SELECT count(*) >= %(n)s
                  AND count(DISTINCT session_id) >= %(s)s
                  FROM tool_calls
                 WHERE split_part(client, '/', 1) = g.label
                   AND session_id IS NOT NULL
                   AND ts >= g.gap_start - make_interval(secs => 3600)
                   AND ts <= g.gap_start)
           AND EXISTS (SELECT 1 FROM tool_calls
                        WHERE ts > g.gap_start
                          AND ts >= g.gap_end - make_interval(secs => %(w)s)
                          AND ts < g.gap_end
                          AND split_part(client, '/', 1) IS DISTINCT FROM g.label)
         ORDER BY g.label
        """,
        {
            "w": window_s,
            "max": max_silence_s,
            "n": min_calls,
            "s": min_sessions,
            "as_of": as_of,
        },
    ).fetchall()
    return [str(r[0]) for r in rows]


__all__ = [
    "ENDPOINT_DARK_MAX_SILENCE_S",
    "ENDPOINT_DARK_MIN_CALLS",
    "ENDPOINT_DARK_MIN_SESSIONS",
    "ENDPOINT_DARK_WINDOW_S",
    "TOOL_LATENCY_BUDGET_MS",
    "TOOL_LATENCY_BUDGET_OVERRIDES_MS",
    "TOOL_LATENCY_MIN_CALLS",
    "EndpointLatency",
    "FreshnessProbe",
    "IdleLane",
    "LoopUtilisation",
    "OverlapLatency",
    "ToolLatency",
    "activity_by_handler",
    "backlog_counts",
    "compute_backlog_counts",
    "endpoint_dark",
    "fetch_freshness_timestamps",
    "idle_lanes",
    "liveness_by_handler",
    "loop_utilisation",
    "tool_latency",
    "tool_latency_budget_ms",
    "tool_latency_by_endpoint",
    "tool_latency_overlap",
]

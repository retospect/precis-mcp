"""ChunkRow-level CRUD against the v2 ``chunks`` table — the composed
:class:`ChunkStore` sub-store, reached as ``store.chunks``.

"Block" was the v1 name for this Python facade (the table itself has
always been ``chunks``); the vocab-compaction rename (stage B) dropped
it in favour of the same word at every level:
``ChunkRow.id``→``chunks.chunk_id``, ``ChunkRow.ord``→``chunks.ord``,
``ChunkRow.slug``→``chunks.meta->>'slug'``, ``ChunkRow.embedding``→LEFT JOIN
``chunk_embeddings`` on the default embedder, ``ChunkRow.density``→LEFT
JOIN ``chunk_tags``+``tags`` filtered ``namespace='DENSITY'``.

Two v2-only columns: ``chunks.chunk_kind`` (required FK to
``chunk_kinds.slug``; :meth:`insert_chunks` defaults ``'paragraph'``
absent a hint — richer typing (cards/figures/equations) writes
directly via ``precis.ingest.db_writer``, bypassing this mixin) and
``chunks.section_path`` (TEXT[], from ``ChunkInsert.meta['section_path']``
or ``{}``).

Scope: insert/get/list/count/density+embedding update/random/
chunks_missing_embeddings, plus lexical/semantic/RRF-fused search.
``pool`` comes from the shared :class:`~precis.store.core.StoreCore`.
"""

from __future__ import annotations

import os
import random
import re
import time
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pgvector import Vector
from psycopg import Connection
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from precis.errors import BadInput, Internal
from precis.store._mappers import (
    _CHUNKS_COLS,
    _CHUNKS_COLS_LEN,
    _REFS_COLS_ALIASED,
    _REFS_COLS_LEN,
    _chunk_noise_clauses,
    _coerce_vector,
    _row_to_chunk,
    _row_to_ref,
    _upsert_tag,
)
from precis.store._salience import background_actor_active
from precis.store._search_cut import fixed_floors_enabled, semantic_fold_distance
from precis.store.core import StoreCore

#: Divide cover-density rank by 1 + log(document length), so scattered
#: matches in large chunks do not crowd out focused lexical evidence.
LEX_RANK_NORMALIZATION = 1

# Cast scripts opt out of retrieval independently of other no_index chunks.
_CAST_SEARCH_EXCLUSION = (
    "NOT (r.kind = 'draft' AND COALESCE(r.meta ? 'cast', false) "
    "AND (c.meta->>'no_index') IS NOT DISTINCT FROM 'true')"
)

# Failure diagnostics are forensics: read through the job card, never found
# by search (the lexical tsv would otherwise match them).
_FAILURE_DETAIL_EXCLUSION = "c.chunk_kind <> 'job_failure_detail'"


#: Whitelist mapping a background actor's name to its per-actor rotation
#: column on ``chunks``. The column name is interpolated into selection /
#: touch SQL (it can't be a bind param), so it MUST come from this dict
#: and never from caller input — an unknown actor is a KeyError, not an
#: injection vector. Add a row here (plus the column via a migration) to
#: introduce a new attention actor.
_ATTENTION_COLUMNS: dict[str, str] = {
    "dream": "last_dreamt",
    "watch": "last_watched",
}

#: Hard ceiling on the total leg count (lexical + semantic) accepted by
#: :meth:`ChunkStore.search_chunks_multi`. The MCP surface and the
#: paper handler cap ``queries=`` / ``answers=`` at 8 each; this is the
#: last-resort bound for direct (agentic-tier) callers.
_MULTI_LEG_HARD_CAP = 32

#: ``search_chunks_multi`` pool widening for the ``per_paper`` collapse:
#: the per-leg pool caps *chunks* before refs collapse, so a pool
#: dominated by one ref's chunks leaves the collapsed window short of
#: ``offset + limit`` — hiding later refs and the caller's one-row
#: continuation probe. When that happens the legs re-run with the pool
#: grown by this factor per round …
_MULTI_POOL_WIDEN_FACTOR = 4
#: … up to this multiple of the initial pool. The cap keeps a genuinely
#: skewed corpus (one ref with more matching chunks than any bounded
#: pool covers) from turning pagination into unbounded re-scans; the
#: collapsed contract stays pool-bounded, like ``ref_counts_out``.
_MULTI_POOL_WIDEN_MAX = 8

#: Default draft over-weight for the dream seed — a draft sorts as if it
#: were this many days more overdue (see :meth:`select_dream_seed`).
#: "kinda" over-weight: large enough that drafts win when even mildly
#: due, small enough that a weeks-overdue paper still out-scores a fresh
#: draft. Tune / disable via ``PRECIS_DREAM_DRAFT_BOOST_DAYS``.
_DREAM_DRAFT_BOOST_DAYS_DEFAULT = 2.0

#: pgvector's HNSW scan stops after ``hnsw.ef_search`` candidates; filtered ANN
#: queries need it at least this wide (scaled by the LIMIT, below).
_ANN_EF_SEARCH_MIN = 40
#: Hard ceiling pgvector itself enforces on ``hnsw.ef_search``.
_ANN_EF_SEARCH_MAX = 1000
#: ``ef_search`` = this × the LIMIT (clamped) — headroom for the post-filter.
_ANN_EF_SEARCH_PER_LIMIT = 4
#: Bound on tuples an iterative HNSW scan may visit hunting for filtered rows.
_ANN_MAX_SCAN_TUPLES = 200_000
#: First pgvector release with ``hnsw.iterative_scan`` / ``hnsw.max_scan_tuples``.
_ANN_ITERATIVE_MIN_VERSION = (0, 8, 0)

#: Server-side deadline (ms) for the next ANN search on this context, set by
#: the cross-kind fan-out so an abandoned kind's scan is cancelled by Postgres
#: instead of running on after the client gave up (gr495190). ``None`` = none.
ANN_STATEMENT_TIMEOUT_MS: ContextVar[int | None] = ContextVar(
    "precis_ann_statement_timeout_ms", default=None
)

#: Process-wide cache of "does the server's pgvector have the iterative-scan
#: GUCs?" — ``None`` until the first :func:`_prepare_filtered_ann` call.
_ann_iterative_supported: bool | None = None


def _vec_param(query_vec: list[float] | Vector) -> Vector:
    """Bind a query embedding as one pgvector value, not a float array.

    A plain ``list[float]`` falls to psycopg's generic array dumper, which
    dispatches a dumper per element in pure Python under the GIL — 59% of
    serve's GIL time at N=32 (me691729,
    py-spy section). ``Vector`` takes the dumper ``register_vector``
    installed in ``pool.configure``: one numpy ``tobytes``. Same float4
    values reach the server either way (the old ``float8[]::vector`` cast
    rounds to nearest, as numpy's ``>f4`` does).
    """
    return query_vec if isinstance(query_vec, Vector) else Vector(query_vec)


def _ann_statement_cap_ms() -> int | None:
    """The tightest ``statement_timeout`` (ms) for a statement on an ANN
    leg starting *now*.

    Two bounds may apply: ``ANN_STATEMENT_TIMEOUT_MS`` — the fan-out's
    per-kind cap, written at dequeue — and, inside a bounded-call scope,
    :func:`~precis.store.pool.checkout_budget_cap_ms`, the fresher
    ``min(per-statement cap, budget remaining)``. The smaller wins;
    ``None`` = unbounded.
    """
    timeout_ms = ANN_STATEMENT_TIMEOUT_MS.get()
    # gr664954: both bounds age after they are computed — the dequeue-
    # time cap and the checkout's own SET LOCAL. The freshest bound is
    # the scope's remaining budget *now*; take the tightest so a
    # statement that starts late cannot outlive the call deadline.
    from precis.store.pool import checkout_budget_cap_ms

    cap_ms = checkout_budget_cap_ms()
    if cap_ms is not None:
        timeout_ms = cap_ms if timeout_ms is None else min(timeout_ms, cap_ms)
    return timeout_ms


def _apply_ann_statement_cap(conn: Connection) -> None:
    """Write :func:`_ann_statement_cap_ms` as this transaction's
    ``statement_timeout``. No-op unbounded.

    SET LOCAL semantics (``is_local=true``), like the GUCs
    :func:`_prepare_filtered_ann` writes: pgbouncer transaction mode must
    not see it leak to another client. The value freezes at write time,
    so every further statement on the checkout needs its own call — a
    probe or GUC write that spends budget leaves the next statement
    holding a stale bound (gr664954, review td674196).
    """
    timeout_ms = _ann_statement_cap_ms()
    if timeout_ms is not None:
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (str(max(int(timeout_ms), 1)),),
        )


def _prepare_filtered_ann(conn: Connection, limit: int) -> None:
    """Make a *filtered* HNSW nearest-neighbour query return its full LIMIT.

    Defect this guards: pgvector applies every predicate other than the
    ORDER BY (``r.kind``, ref/tag/ord filters, distance floor) **after**
    the HNSW scan, which yields only ``hnsw.ef_search`` candidates. Over
    the single global index (millions of paper chunks) a rare kind's
    nearest 40 chunks are all papers, so the filtered result is empty or
    short — silently. ``strict_order`` iterative scan keeps scanning until
    the LIMIT is met (bounded by ``max_scan_tuples``) and keeps the result
    exactly ordered, so the caller's ORDER BY ... LIMIT needs no re-sort.

    Call on the query's own connection immediately before the ANN
    statement. ``set_config(..., true)`` is ``SET LOCAL``: it lasts for the
    current transaction only, which is what pgbouncer's transaction mode
    needs (a plain SET would leak to another client). Every statement on
    that checkout — the version probe, the GUC write — runs under a cap
    derived at its own start, and the last re-cap is the bound the
    caller's ANN statement inherits (a value frozen at entry would let a
    statement starting late outlive the call deadline — gr664954).

    Version guard: pgvector < 0.8 has no such GUCs and a ``SET`` of them
    errors (poisoning the transaction), so the installed extension version
    is read once and cached; older servers get a no-op. (A savepoint-and-
    catch alternative is wrong here: ``conn.transaction()`` on an idle
    connection would COMMIT on exit and discard the ``SET LOCAL``.)
    """
    global _ann_iterative_supported
    # gr664954 (review td674196): every statement here — the version
    # probe, the GUC write — gets a cap derived *now*, and the last
    # re-cap is the bound the caller's ANN statement inherits: a value
    # frozen at entry would let a statement starting late outlive the
    # call deadline.
    _apply_ann_statement_cap(conn)
    if _ann_iterative_supported is None:
        row = conn.execute(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        ).fetchone()
        supported = False
        if row is not None:
            try:
                parts = tuple(int(p) for p in str(row[0]).split(".")[:3])
                supported = parts >= _ANN_ITERATIVE_MIN_VERSION
            except ValueError:
                supported = False
        _ann_iterative_supported = supported
    if _ann_iterative_supported:
        # The probe above spent the budget the entry cap measured — the
        # GUC write is bounded by what remains *now*.
        _apply_ann_statement_cap(conn)
        ef = min(
            _ANN_EF_SEARCH_MAX,
            max(_ANN_EF_SEARCH_MIN, _ANN_EF_SEARCH_PER_LIMIT * max(int(limit), 1)),
        )
        conn.execute(
            "SELECT set_config('hnsw.iterative_scan', 'strict_order', true), "
            "       set_config('hnsw.max_scan_tuples', %s, true), "
            "       set_config('hnsw.ef_search', %s, true)",
            (str(_ANN_MAX_SCAN_TUPLES), str(ef)),
        )
    _apply_ann_statement_cap(conn)


#: Kinds the global HNSW index serves well on its own: they dominate it, so
#: a post-filter over its nearest candidates keeps nearly every row (paper is
#: ~92% of prod's embeddings; 0.3 s measured 2026-10-17). No partial index.
_ANN_GLOBAL_KINDS: frozenset[str] = frozenset({"paper"})
#: Kinds big enough for their own partial HNSW index (>= 5,000 embedded
#: chunks on prod, 2026-10-17; migration 0226).
#: ``precis backfill-embedding-kinds`` builds one per kind CONCURRENTLY under
#: :func:`ann_partial_index_name`; until that index is valid and the kind's
#: fill is done (the 0242 ``chunk_embeddings_kind_ready`` marker, or the
#: 0226 CHECK once validated for every kind at once) the kind stays on the
#: global index. Adding a kind here and re-running the command is the
#: whole change.
#:
#: ``skill`` is deliberately absent: SkillHandler searches a file-backed
#: in-process corpus index (``precis/skill_index``) and no skill rows
#: exist in ``chunk_embeddings`` — a partial there would index zero rows
#: and ``precis post-migration-check`` would demand it forever.
_ANN_PARTIAL_KINDS: tuple[str, ...] = (
    "job",
    "anki",
    "orcid",
    "draft",
    "memory",
    "news",
    "perplexity-research",
    "websearch",
    "patent",
    "quest",
    "semanticscholar",
    "tex",
    "gripe",
    "conv",
)

#: Per-kind partial HNSW indexes dropped as dead weight and never
#: rebuilt. gr575086 (migration 0312) dropped ``draft`` and ``quest``
#: alongside ``tex`` at idx_scan=0 — but that zero-scan window was a
#: consequence, not a verdict: with the indexes gone, the cross-kind
#: fan-out's route probe skipped those kinds' ANN legs up front (a
#: missing partial routes over the paper-dominated global index, a scan
#: that cannot fit the per-kind budget), so nothing ever scanned the
#: indexes or the fallback. gr698809 revives ``draft`` and ``quest``:
#: both are now tier-1 cross-kind kinds whose semantic leg the merge
#: waits for, and their indexes are the missing piece. The rebuild is
#: the recorded 0226 post-step — ``precis backfill-embedding-kinds
#: --apply`` runs two CONCURRENTLY HNSW builds (441 + 98 MB on prod at
#: drop time) — and ``precis post-migration-check`` names the missing
#: indexes (warning only, never a deploy gate) until it runs. ``tex``
#: stays dropped. Kinds in this set stay in ``_ANN_PARTIAL_KINDS``: the
#: router treats a missing partial exactly like an unready one (global
#: + post-filter), and a rebuilt index serves again with no code change.
#: The set only narrows what the index pipeline builds and expects.
_ANN_DROPPED_PARTIAL_KINDS: frozenset[str] = frozenset({"tex"})

#: The per-kind partials that should exist: ``precis
#: backfill-embedding-kinds`` builds one per kind here, and
#: ``precis post-migration-check`` names any that are missing or
#: INVALID (``migration_postchecks._pending_ann_indexes``).
_ANN_PARTIAL_INDEX_KINDS: tuple[str, ...] = tuple(
    k for k in _ANN_PARTIAL_KINDS if k not in _ANN_DROPPED_PARTIAL_KINDS
)


def ann_partial_index_name(kind: str) -> str:
    """Name of ``kind``'s partial HNSW index on ``chunk_embeddings``."""
    return "chunk_embeddings_vec_hnsw_" + kind.replace("-", "_") + "_idx"


#: Seconds a cached :func:`_ann_kind_state` answer stays fresh. Bounds how
#: long a process keeps the pre-backfill route after a gate validates.
_ANN_STATE_TTL_S = 60.0
#: ``(host, port, dbname)`` -> ``(fetched_at, state)``.
_ann_state_cache: dict[tuple[str, int, str], tuple[float, _AnnState]] = {}

#: Per-index readiness keyed by the kind literal in each partial index's
#: predicate (``kind = '<k>'``), restricted to the canonical index names so a
#: stale ``*_ccnew``/``*_ccold`` leftover of a failed CONCURRENTLY build
#: cannot flip a kind's flag. ``indisready`` joins ``indisvalid``: a build
#: still scanning sets valid-but-not-ready. How these three probes combine
#: into the route's fill gate is defined once in :func:`_ann_kind_state`.
_ANN_STATE_SQL = """
SELECT
  coalesce((SELECT convalidated FROM pg_constraint
             WHERE conrelid = 'chunk_embeddings'::regclass
               AND conname = 'chunk_embeddings_ref_kind_filled'), false),
  (SELECT coalesce(jsonb_object_agg(k, ready), '{}'::jsonb) FROM (
        SELECT substring(pg_get_expr(i.indpred, i.indrelid)
                         FROM '\\(kind = ''([^'']+)''::text\\)') AS k,
               i.indisvalid AND i.indisready AS ready
          FROM pg_index i
          JOIN pg_class ic ON ic.oid = i.indexrelid
          JOIN pg_am am ON am.oid = ic.relam
         WHERE i.indrelid = 'chunk_embeddings'::regclass
           AND am.amname = 'hnsw'
           AND ic.relname ~ '^chunk_embeddings_vec_hnsw_.+_idx$'
           AND pg_get_expr(i.indpred, i.indrelid) ~ '\\(kind = '''
       ) s),
  -- NULL regclass (pre-0242 DB) or a role without SELECT (grants are
  -- provisioned out of tree) both mean "no markers": coalesce → false.
  coalesce(has_table_privilege(
             to_regclass('chunk_embeddings_kind_ready'), 'SELECT'), false)
"""

#: Marker table the backfill upserts per fill-complete kind (migration 0242).
_ANN_KIND_READY_TABLE = "chunk_embeddings_kind_ready"


@dataclass(frozen=True)
class _AnnState:
    """One probe of the kind-scoped ANN gates (migrations 0226 + 0242).

    * ``filled``: the ``chunk_embeddings_ref_kind_filled`` CHECK is
      validated — every row carries its ref's kind, so every kind is
      fill-complete (the fast path).
    * ``present`` / ``indexed``: kinds whose canonical partial HNSW index
      exists / exists and is valid+ready (from the index predicates).
    * ``marked``: kinds the backfill marked fill-complete in
      ``chunk_embeddings_kind_ready`` — the per-kind gate that lets a kind
      route before the CHECK validates. Almost monotone (upsert, never
      deleted): the one edge that can stale a marker is a ref re-kinded
      while it still has unfilled rows — gr515083 keeps the only re-kind
      site filling its stragglers in the re-kind transaction, and a
      ratchet test bars a new ``UPDATE refs`` site from assigning
      ``kind`` without the same handling.
    """

    filled: bool
    present: frozenset[str]
    indexed: frozenset[str]
    marked: frozenset[str]

    def kind_ready(self, kind: str) -> bool:
        """``kind`` may use its partial index: the index serves AND no
        unfilled row resolves to ``kind`` (marked by the backfill, or the
        validated CHECK covering every kind)."""
        return kind in self.indexed and (self.filled or kind in self.marked)


def _reset_ann_state_cache() -> None:
    """Drop cached :func:`_ann_kind_state` answers (tests, after a backfill)."""
    _ann_state_cache.clear()


def _ann_kind_state(conn: Connection) -> _AnnState:
    """The kind-scoped ANN gates for routing (migrations 0226 + 0242).

    Canonical fill-gate semantics — every consumer routes through this:

    A kind may answer over its partial HNSW index iff that index exists,
    is valid+ready (``indexed``), AND the kind's ref/kind fill is proven
    complete. Fill has two proofs:

    * ``marked`` — per kind: the backfill wrote the kind into
      ``chunk_embeddings_kind_ready`` (0242), so a kind can route as
      soon as its own fill finishes.
    * ``filled`` — global: the ``chunk_embeddings_ref_kind_filled``
      CHECK validated, proving every row carries its ref's kind — every
      kind at once. ``filled`` in this module always means the
      validated global CHECK, never a per-kind state.

    :meth:`_AnnState.kind_ready` combines them:
    ``indexed AND (filled OR marked)``. When the marker table is absent
    (pre-0242 database) or the search role holds no SELECT on it (grants
    are provisioned out of tree) ``marked`` is empty and the CHECK is
    the only fill gate — the pre-0242 behaviour, never an error.

    Cached per database for :data:`_ANN_STATE_TTL_S`.
    """
    info = conn.info
    key = (str(info.host), int(info.port or 0), str(info.dbname))
    now = time.monotonic()
    hit = _ann_state_cache.get(key)
    if hit is not None and now - hit[0] < _ANN_STATE_TTL_S:
        return hit[1]
    row = conn.execute(_ANN_STATE_SQL).fetchone()
    filled = bool(row[0]) if row else False
    index_of = dict((row[1] if row else None) or {})
    marked: frozenset[str] = frozenset()
    if row and row[2]:
        # Second statement on this checkout — re-derive the remaining
        # budget or the marker read inherits the stale bound the
        # catalogue probe ran under (gr664954, review td674196).
        from precis.store.pool import apply_checkout_budget

        apply_checkout_budget(conn)
        marked = frozenset(
            str(r[0]) for r in conn.execute(f"SELECT kind FROM {_ANN_KIND_READY_TABLE}")
        )
    state = _AnnState(
        filled=filled,
        present=frozenset(str(k) for k in index_of if k),
        indexed=frozenset(str(k) for k, ok in index_of.items() if k and ok),
        marked=marked,
    )
    _ann_state_cache[key] = (now, state)
    return state


def ann_route_plan(
    conn: Connection, kind: str | None, kinds: list[str] | None = None
) -> dict[str, Any]:
    """The ANN route a kind-scoped semantic leg *would* take — read-only.

    The plan half of :func:`_ann_route` for ``search(view='plan')``
    (gr503028): the route, the resolved kind, the index name the planner
    can use (``None`` on the exact path) and a one-line reason, so an
    agent can tell a slow search (global fallback) from a wrong one
    without running it. The fill-gate vocabulary in ``reason`` is
    :func:`_ann_kind_state`'s.
    """
    route, route_kind = _ann_route(conn, kind, kinds)
    index: str | None
    if route == "partial":
        assert route_kind is not None
        index = ann_partial_index_name(route_kind)
        state = _ann_kind_state(conn)
        reason = "per-kind partial HNSW index (valid" + (
            ", all kinds filled)" if state.filled else ", kind fill-complete)"
        )
    elif route == "exact":
        index = None
        reason = (
            "retired cards dominate the Anki HNSW index — exact distance over live cards"
            if route_kind == "anki"
            else "small kind — kind filter + exact distance scan, no HNSW index"
        )
    else:
        index = "chunk_embeddings_vec_hnsw_idx"
        if route_kind is None:
            reason = "no single kind — global index + post-filter"
        elif route_kind in _ANN_GLOBAL_KINDS:
            reason = (
                "kind dominates the global index — post-filter keeps "
                "nearly all candidates, no partial index"
            )
        else:
            state = _ann_kind_state(conn)
            if route_kind not in state.present:
                reason = "kind's partial index is missing — global index + post-filter"
            elif route_kind not in state.indexed:
                reason = (
                    "kind's partial index is invalid or not ready — "
                    "global index + post-filter"
                )
            else:
                reason = (
                    "kind's ref/kind backfill is incomplete — global "
                    "index + post-filter"
                )
    return {"route": route, "kind": route_kind, "index": index, "reason": reason}


def _ann_route(
    conn: Connection, kind: str | None, kinds: list[str] | None
) -> tuple[str, str | None]:
    """Pick how a semantic leg finds its nearest rows for a kind filter.

    Returns ``(route, kind)``:

    * ``"global"`` — the global HNSW index plus post-filter (the pre-0226
      path): no single kind, a kind in :data:`_ANN_GLOBAL_KINDS`, or a kind
      in :data:`_ANN_PARTIAL_KINDS` whose index is missing or invalid or
      whose fill gate (:func:`_ann_kind_state`) is unmet.
    * ``"partial"`` — the kind's own partial HNSW index (``ce.kind = <k>``):
      the index exists, is valid+ready, and the kind meets the fill gate
      :func:`_ann_kind_state` defines.
    * ``"exact"`` — Anki and small kinds (< 5,000 embedded chunks when 0226
      was cut): filter to live chunks, then compute exact distance.
      Query-only, so it needs neither the backfill nor an index.

    A ``kinds`` list of one counts as that kind; longer lists stay global
    (the cross-kind fan-out splits them into single-kind calls).
    """
    k = kind if kinds is None else (kinds[0] if len(kinds) == 1 else None)
    if k is None or k in _ANN_GLOBAL_KINDS:
        return "global", k
    # gr746586: iterative HNSW scans walk past retired cards that dominate
    # the Anki index. Keep index maintenance intact pending operator cleanup.
    if k == "anki" or k not in _ANN_PARTIAL_KINDS:
        return "exact", k
    return ("partial", k) if _ann_kind_state(conn).kind_ready(k) else ("global", k)


def _ann_core_sql(
    route: str, kind: str | None, *, select: str, body: str, dist: str
) -> tuple[str, bool]:
    """The nearest-``LIMIT`` core of a semantic leg, shaped for ``route``.

    ``body`` is ``FROM ... WHERE ...`` over ``ce`` (``chunk_embeddings``).
    Placeholders, in order: query vector, then those inside ``body``, then
    (when the returned flag is True) the query vector again for the ORDER BY,
    then the LIMIT.

    The exact route computes the distance inside an ``OFFSET 0`` subquery
    with no ORDER BY, so no HNSW index can serve it: the planner reaches the
    rows through the kind filter and sorts. The partial route adds the kind
    as a literal, because a partial index only matches a predicate it can
    prove at plan time (a bind parameter in a generic plan cannot).
    """
    if route == "exact":
        return (
            f"SELECT * FROM (SELECT {select}, (ce.vector <=> %s::vector) AS {dist} "
            f"{body} OFFSET 0) e ORDER BY e.{dist} ASC LIMIT %s",
            False,
        )
    if route == "partial":
        assert kind is not None
        body = f"{body} AND ce.kind = '{kind.replace(chr(39), chr(39) * 2)}'"
    return (
        f"SELECT {select}, (ce.vector <=> %s::vector) AS {dist} {body} "
        "ORDER BY ce.vector <=> %s::vector ASC LIMIT %s",
        True,
    )


def _draft_dream_boost_seconds() -> float:
    """Draft dream over-weight in seconds, from ``PRECIS_DREAM_DRAFT_BOOST_DAYS``
    (float days; ``0`` disables). Garbage / negative → the default."""
    raw = os.environ.get("PRECIS_DREAM_DRAFT_BOOST_DAYS")
    if raw is None:
        days = _DREAM_DRAFT_BOOST_DAYS_DEFAULT
    else:
        try:
            days = float(raw)
        except ValueError:
            days = _DREAM_DRAFT_BOOST_DAYS_DEFAULT
        if days < 0:
            days = _DREAM_DRAFT_BOOST_DAYS_DEFAULT
    return days * 86_400.0


from precis.store._secret_scope import secret_fence, secret_fence_for
from precis.store._tag_filter import (
    build_tag_filter,
    is_refuted_tag,
    is_speculative_tag,
    is_wiki_tag,
    refuted_fence,
    speculative_fence,
    wiki_fence,
)
from precis.store.types import ChunkInsert, ChunkRow, Density, Ref
from precis.utils import handle_registry, search_trace
from precis.utils.angle import angle_anchors
from precis.utils.canon import RANK_BONUS, boost_ref_ids, lexical_q
from precis.utils.rank_fusion import reciprocal_rank_fusion

if TYPE_CHECKING:
    from precis.store.store import Store

# Default chunk_kind for inserts via this mixin. Phase 2 keeps the
# block surface kind-agnostic; ingesters that want richer typing
# (cards at ord<0, figures, equations) bypass insert_chunks and use
# precis.ingest.db_writer directly.
_DEFAULT_CHUNK_KIND = "paragraph"


def _coerce_year(value: int | str) -> int:
    """Validate a publish-date-filter bound: an int in 1500..2100.

    Raises :class:`BadInput` (not ValueError) so a bad ``after=`` /
    ``before=`` surfaces as a clean agent-facing error. The handler
    validates first; this is the store-side guard that also makes
    literal interpolation in :func:`_year_range_clauses` provably safe.
    """
    try:
        iv = int(value)
    except (TypeError, ValueError):
        raise BadInput(
            f"year must be an integer, got {value!r}",
            next="search(kind='paper', q='…', after=2019, before=2023)",
        ) from None
    if not (1500 <= iv <= 2100):
        raise BadInput(
            f"year {iv} out of plausible range (1500..2100)",
            next="search(kind='paper', q='…', after=2019, before=2023)",
        )
    return iv


def _year_range_clauses(year_from: int | None, year_to: int | None) -> list[str]:
    """Parameterless ``r.year`` range predicates for the paper
    publish-date filter (``search(kind='paper', after=…, before=…)``).
    Bounds interpolate as **integer literals**, not bind params, so the
    clause splices safely into *both* CTEs of the fused query (same
    discipline as ``speculative_fence``/``wiki_fence``); each value is
    hard-coerced via :func:`_coerce_year` first, so no injection surface.
    ``year IS NULL`` papers fall out (NULL comparisons are false)."""
    out: list[str] = []
    if year_from is not None:
        out.append(f"r.year >= {_coerce_year(year_from)}")
    if year_to is not None:
        out.append(f"r.year <= {_coerce_year(year_to)}")
    return out


#: tz-aware floor for recency sorting when a ref has no ``created_at``
#: (defensive — real refs always carry one; a NULL sinks to the bottom).
_EPOCH = datetime(1, 1, 1, tzinfo=UTC)


def _kind_date_where(
    kinds: list[str] | None,
    kind: str | None,
    created_from: datetime | None,
    created_to: datetime | None,
) -> tuple[list[str], list[Any]]:
    """Kind-set + ``refs.created_at`` range predicates for cross-kind
    search. ``kinds`` (``r.kind = ANY(%s)``) takes precedence over
    single ``kind``; pass one or neither. ``created_from``/``created_to``
    filter ``refs.created_at`` (general cross-kind recency, distinct
    from paper-only ``r.year``). Returns aligned ``(clauses, params)`` —
    uses bind params (unlike :func:`_year_range_clauses`), so it's for
    single-leg methods, not the dual-CTE fused query."""
    clauses: list[str] = []
    params: list[Any] = []
    if kinds is not None:
        clauses.append("r.kind = ANY(%s)")
        params.append(list(kinds))
    elif kind is not None:
        clauses.append("r.kind = %s")
        params.append(kind)
    if created_from is not None:
        clauses.append("r.created_at >= %s")
        params.append(created_from)
    if created_to is not None:
        clauses.append("r.created_at <= %s")
        params.append(created_to)
    return clauses, params


def _chunk_scope_clauses(
    chunk_kinds: list[str] | None, chunk_ids: list[int] | None
) -> list[str]:
    """Parameterless chunk-level scoping clauses (draft headers-only /
    subtree search). Like :func:`_year_range_clauses`, literal not bind
    params, so they splice safely into both fused-query CTEs.
    ``chunk_kinds`` are validated ``[a-z_]+``, ``chunk_ids`` int-coerced
    — no injection surface."""
    import re

    out: list[str] = []
    if chunk_kinds:
        for k in chunk_kinds:
            if not re.fullmatch(r"[a-z_]+", k):
                raise BadInput(f"bad chunk_kind {k!r}")
        joined = ",".join(f"'{k}'" for k in chunk_kinds)
        out.append(f"c.chunk_kind IN ({joined})")
    if chunk_ids is not None:
        if not chunk_ids:
            out.append("FALSE")  # empty whitelist → match nothing
        else:
            joined_ids = ",".join(str(int(i)) for i in chunk_ids)
            out.append(f"c.chunk_id IN ({joined_ids})")
    return out


#: OR-ed fallback tsquery for a lexical leg whose strict AND query came
#: back empty (gr510534 scoped, gr614169 unscoped).
#: ``websearch_to_tsquery`` ANDs every term, so a multi-word
#: natural-language query whose words live in *different* chunks matches
#: nothing — a false "no blocks" while each single keyword hits (prod
#: 2026-10-23: 'AMOC strengthening weakening response to regional MCB'
#: scoped to one paper: 0 AND hits, 58 OR hits; the memory-ablation bench
#: then measured the same failure corpus-wide: the AND query was empty
#: for 11 of 25 QASPER quick questions, lexical-only recall@5 0.054 —
#: hybrid degraded to semantic-only exactly when the query was long,
#: which is what agents and humans ask).
#: When the strict leg comes back empty, the same term set is retried
#: OR-ed — the ``_pcb_ops`` idiom: flip ``plainto_tsquery``'s '&' to '|'
#: at the tsquery-text level. ``plainto`` also drops the question's
#: stopwords, so the OR is over content terms.
#: The scalar expression only — in a FROM clause it needs a
#: ``(SELECT <expr>) qq(qq)`` wrapper (a bare ``expr::type`` can't take a
#: table alias); the fused leg wraps it the same way.
_OR_TSQUERY = "replace(plainto_tsquery('english', %s)::text, '&', '|')::tsquery"

#: Websearch operators the OR retry cannot express: ``plainto_tsquery``
#: flattens a ``-negated`` term or a ``"quoted phrase"`` into positive OR
#: terms, inverting the query's intent. A bare ``or`` needs no guard —
#: plainto drops it as a stopword, so the retry ORs the same term set
#: websearch did. A hyphen before an uppercase letter or digit ('-NH',
#: '-OH', '-1') is group notation in scientific text, not a negation —
#: guarding on it silently killed the whole recall fallback (gr681469),
#: so only a lowercase ``-word`` counts as an operator.
_TSQUERY_OP_RE = re.compile(r'"|(?:^|\s)-(?![A-Z0-9])\S')

#: Minimum words before an *unscoped* query earns the OR retry
#: (gr614169). Inside one ref any multi-word query retries — every term
#: is on-topic there. Corpus-wide a one- or two-word partial match is
#: more often noise than signal ('PV efficiency' hitting 'efficiency'
#: alone); three or more words is where natural-language questions —
#: and the spread-terms failure the bench measured — begin.
_OR_RETRY_MIN_WORDS = 3

#: A pasted entity handle (``me52888``) — two letters + digits, the shape
#: :func:`precis.utils.entity_courtesy.entity_handles` extracts from prose.
_HANDLE_NEEDLE = re.compile(r"\[?[a-z]{2}\d+\]?", re.IGNORECASE)


def _lexical_chunk_source(kind: str | None, *, memory_substring: bool = False) -> str:
    """Fetch selected small corpora by ref before applying text predicates.

    OFFSET 0 keeps PostgreSQL from flattening the lateral join and scanning
    corpus-wide chunk indexes for memory substrings or small-kind OR retries.
    """
    if memory_substring or kind in {"anki", "taxon"}:
        return (
            "refs r CROSS JOIN LATERAL ("
            "SELECT c.* FROM chunks c WHERE c.ref_id = r.ref_id OFFSET 0"
            ") c"
        )
    return "chunks c JOIN refs r ON r.ref_id = c.ref_id"


def _lexical_match(
    q: str, kind: str | None, kinds: list[str] | None
) -> tuple[str, list[Any]]:
    """Match handle-shaped memory queries as body substrings.

    Any pasted handle (``me52888``, ``[gr826786]``) or bare decimal is a
    reference, not prose: the FTS leg tokenizes the needle, so a decimal
    spelling (``199973``) never matches the stored handle lexeme and a
    bracketed or token-embedded handle hides inside a URL. Per gr826786
    no handle spelling should depend on tsvector tokenization at all —
    the substring scan is the honest contract for a pasted handle.
    """
    needle = q.strip()
    if _memory_only(kind, kinds) and (
        needle.isascii()
        and (needle.isdecimal() or _HANDLE_NEEDLE.fullmatch(needle) is not None)
    ):
        return "c.text ILIKE %s ESCAPE '\\'", [_ilike_contains(needle)]
    return "c.tsv @@ qq.qq", []


def _or_retry(
    q: str,
    scope_ref_id: int | None,
    *,
    kind: str | None = None,
    machine_recall: bool = False,
) -> bool:
    """Whether an empty strict lexical leg retries with its terms OR-ed.

    The AND leg's precision contract stands whenever it returns rows:
    the retry only fills an *empty* leg — recall, never a reordering.
    Scoped retries any multi-word query (gr510534); unscoped needs
    :data:`_OR_RETRY_MIN_WORDS` words (gr614169). An operator query
    (``-term``, ``"phrase"``) never retries (see :data:`_TSQUERY_OP_RE`).
    Cross-memory chunk search keeps strict lexical eligibility on the
    human-rendered paths (gr779000); the machine recall paths
    (``semantic_only_cut`` — ``view='index'``, the cross-kind stream)
    keep the retry, since no human reads the refinement hint there and
    a paraphrase must still recall (td783125).
    """
    if kind == "memory" and scope_ref_id is None and not machine_recall:
        return False
    if _TSQUERY_OP_RE.search(q) is not None:
        return False
    min_words = 2 if scope_ref_id is not None else _OR_RETRY_MIN_WORDS
    return len(q.split()) >= min_words


def _rare_paper_refs(conn: Connection, q: str) -> list[int]:
    """Find live papers carrying the rarest indexed terms of an OR retry.

    Cap work at 32 lexemes and 65 matching chunks per lexeme. A term
    that exhausts the chunk budget is too expensive to classify as rare.
    Count distinct papers so repeated mentions do not increase frequency.
    """
    rows = conn.execute(
        f"""
        WITH terms AS MATERIALIZED (
            SELECT unnest(tsvector_to_array(to_tsvector('english', %s))) AS term
            LIMIT 33
        ), rare AS (
            SELECT hits.ids
            FROM terms
            CROSS JOIN LATERAL (
                SELECT array_agg(DISTINCT ref_id) AS ids
                FROM (
                    SELECT c.ref_id
                    FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                    WHERE c.tsv @@ array_to_tsvector(ARRAY[terms.term])::text::tsquery
                      AND c.retired_at IS NULL AND r.retired_at IS NULL
                      AND r.kind = 'paper' AND (c.ord >= 0 OR c.ord = -1)
                      AND {secret_fence("r", path="search")}
                    LIMIT 65
                ) AS sample
                HAVING count(*) < 65
                   AND count(DISTINCT ref_id) BETWEEN 1 AND 3
            ) AS hits
            WHERE (SELECT count(*) FROM terms) <= 32
        )
        SELECT DISTINCT unnest(ids)
        FROM rare
        WHERE cardinality(ids) = (SELECT min(cardinality(ids)) FROM rare)
        """,
        [q],
    ).fetchall()
    return [row[0] for row in rows]


def _or_corroborates(q: str) -> bool:
    """Whether a partial-term (OR) match counts as lexical corroboration.

    gr514956: a multi-word natural-language query whose terms land in
    different chunks leaves the strict-AND ``lex`` leg empty, so judging
    corroboration on AND alone makes every sem-only hit look
    uncorroborated. Unlike ``lex_any`` (a candidate leg), this is an
    evidence probe on already-returned rows — safe unscoped.
    A one-word query ORs to itself: the ``lex`` leg already says it.
    Terms split on non-word characters, matching what the tsquery sees
    (``cloud-brightening`` is two terms, not one).
    """
    return len(re.findall(r"\w+", q)) > 1


def _ilike_contains(term: str) -> str:
    """``%term%`` with the ``ILIKE`` metachars escaped for ``ESCAPE '\\'``."""
    return (
        "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    )


def _verbatim_backstop(
    scope_ref_id: Any,
    include_ref_ids: Any,
    kind: str | None,
    kinds: list[str] | None = None,
) -> bool:
    """Allow a direct substring scan for explicit ref scopes and memory."""
    return (
        scope_ref_id is not None
        or include_ref_ids is not None
        or _memory_only(kind, kinds)
    )


def _memory_only(kind: str | None, kinds: list[str] | None) -> bool:
    return kind == "memory" if kinds is None else set(kinds) == {"memory"}


_VERBATIM_TSV_CAP = 1000


def _verbatim_pred(terms: list[str], *, scoped: bool = False) -> tuple[str, list[Any]]:
    """Return the shared verbatim search/count predicate and bind params.

    Scoped searches can check the escaped whole phrase directly. Outside
    those scopes, union the indexed keyword matches with phrase matches
    from a capped pool of the newest live TSV candidates (gr681521).
    The cap bounds text checks and can omit older matches. English TSV
    analysis can also miss literal substrings. With no-kwd, the phrase
    leg runs alone under the same scope or cap.
    """
    from precis.bench import switches as bench_switches

    phrase = " ".join(terms)
    pattern = _ilike_contains(phrase)
    kwd = bench_switches.current().kwd
    if scoped:
        phrase_pred = "c.text ILIKE %s ESCAPE '\\'"
        if not kwd:
            return phrase_pred, [pattern]
        return f"(c.keywords @> %s::text[] OR {phrase_pred})", [terms, pattern]

    keyword_ids = (
        "SELECT chunk_id FROM chunks WHERE keywords @> %s::text[] UNION " if kwd else ""
    )
    # LIMIT applies before ILIKE, so older TSV hits cannot extend the text scan.
    return (
        f"""c.chunk_id IN (
            {keyword_ids}
            SELECT candidate.chunk_id
            FROM (
                SELECT ch.chunk_id, ch.text
                FROM chunks ch
                JOIN refs owner ON owner.ref_id = ch.ref_id
                WHERE ch.retired_at IS NULL AND owner.retired_at IS NULL
                  AND ch.tsv @@ plainto_tsquery('english', %s)
                ORDER BY ch.chunk_id DESC
                LIMIT %s
            ) candidate
            WHERE candidate.text ILIKE %s ESCAPE '\\'
        )""",
        ([terms] if kwd else []) + [phrase, _VERBATIM_TSV_CAP, pattern],
    )


def header_card_text(title: str | None, hook: str | None) -> str:
    """``title\nhook`` with empty parts skipped (migration 0198 mirrors it)."""
    parts = [(p or "").strip() for p in (title, hook)]
    return "\n".join(p for p in parts if p)


def _ord_card_clause(card_kinds: tuple[str, ...] | None) -> str:
    """The body-vs-card scope predicate for a search leg. Search
    defaults to body chunks only (``c.ord >= 0``) — synthetic cards
    (``ord < 0``) are ref-level introducers, unwanted in a content hit
    list. ``card_kinds`` opts specific card kinds back in (e.g. paper
    title search wanting ``card_combined`` reachable):
    ``(c.ord >= 0 OR c.chunk_kind IN (...))``. Literal (no bind params,
    same double-splice contract as :func:`_chunk_scope_clauses`); values
    validated ``card_[a-z_]+``."""
    if not card_kinds:
        return "c.ord >= 0"
    import re

    for k in card_kinds:
        if not re.fullmatch(r"card_[a-z_]+", k):
            raise BadInput(f"bad card_kind {k!r}")
    joined = ",".join(f"'{k}'" for k in card_kinds)
    return f"(c.ord >= 0 OR c.chunk_kind IN ({joined}))"


def _strip_abstract_label(text: str) -> str:
    """Drop a leading ``Abstract`` / ``ABSTRACT`` heading word."""
    import re

    return re.sub(r"^\s*abstract[\s.:—-]*", "", text, flags=re.IGNORECASE).strip()


def _looks_like_abstract(text: str, section_path: str) -> bool:
    """True when a chunk's section or leading text marks it abstract."""
    sp = (section_path or "").lower()
    if "abstract" in sp:
        return True
    head = (text or "").lstrip()[:16].lower()
    return head.startswith("abstract")


def _pick_abstract_text(items: list[tuple[str, str]]) -> str:
    """Choose the best abstract-preview text from leading chunks.

    ``items`` is the ordered ``(text, section_path)`` list for one
    ref. See :meth:`ChunkStore.abstract_previews` for the preference
    order. Returns ``""`` when nothing usable is present.
    """
    # 1. An explicit abstract chunk wins (label stripped).
    for text, section_path in items:
        if _looks_like_abstract(text, section_path):
            stripped = _strip_abstract_label(text)
            if len(stripped) >= 40:
                return stripped
    # 2. First substantial leading paragraph.
    pick = next((t for t, _ in items if len(t.strip()) >= 200), "")
    # 3. Longest of the first few chunks.
    if not pick and items:
        pick = max((t for t, _ in items), key=lambda t: len(t.strip()))
    return pick.strip()


# Named slice positions for the ``SELECT chunk_cols, ref_cols, score``
# projection used by every search method below. Derived from the
# canonical column-count constants in ``_mappers`` so adding a
# column to either projection list updates every search method
# automatically — no more "I bumped REFS_COLS and forgot to rejig
# the slices" foot-guns (one such bug shipped in 8.7.0).
_BLOCK_END = _CHUNKS_COLS_LEN
_REF_END = _BLOCK_END + _REFS_COLS_LEN
_SCORE_IDX = _REF_END


def _unpack_search_row(row: tuple) -> tuple[ChunkRow, Ref, float]:
    """Decompose a ``(chunk_cols, ref_cols, score)`` row into typed parts.

    Companion to the search projections above. Variants that need
    to transform the score (e.g. distance→similarity) should index
    by the named constants directly rather than copy this body.
    """
    return (
        _row_to_chunk(row[:_BLOCK_END]),
        _row_to_ref(row[_BLOCK_END:_REF_END]),
        float(row[_SCORE_IDX]),
    )


#: ``chunks (ref_id, ord)`` is UNIQUE, so every one-per-ref card kind
#: owns a fixed negative ord: ``card_combined`` −1 (the ingest-time
#: summary card), ``card_glossary`` −1000 (``workers/paper_glossary.py``,
#: written there not through :meth:`ChunkStore._replace_card_chunk`),
#: ``card_description`` −2 (``workers/card_describe.py``),
#: ``card_gen_abstract`` −1002 (``workers/gen_abstract.py``; paper cards own
#: −2..−5 at ingest and −1001 is ``ensure_abstract_card``'s next slot after
#: the glossary, hence −1002). A new card
#: kind takes the next free negative slot here.
_CARD_KIND_ORD: dict[str, int] = {
    "card_combined": -1,
    "card_glossary": -1000,
    "card_description": -2,
    "card_gen_abstract": -1002,
}


@dataclass(frozen=True)
class ChunkLinkRehome:
    """What a body-chunk rewrite did — or, via
    :meth:`ChunkStore.chunk_link_rehome_preview`, would do — to the link
    endpoints pinned on the doomed chunk(s) (gr782951).

    ``moved`` counts the edges whose chunk endpoint re-homed onto the
    replacement (or de-grounded to ref-level on a clear). ``dropped``
    names the link_ids that could not land — a self-loop the links CHECK
    forbids, or a collapse onto an identical edge under the
    ``NULLS NOT DISTINCT`` unique tuple — and are deleted instead;
    ``evidence_lost`` counts the ``evidence_anchors`` rows that
    cascade-delete with them.
    """

    moved: int
    dropped: tuple[int, ...]
    evidence_lost: int


#: A chunk id no real chunk ever holds (IDENTITY starts at 1) — the
#: preview passes it as the replacement so the write path's own
#: collision predicate names the drops before they happen.
_PREVIEW_CHUNK_ID = -1

#: Post-move endpoint tuple for every link pinned on a doomed chunk.
#: ``%(n)s`` is the replacement chunk id, ``NULL`` on a clear, or
#: :data:`_PREVIEW_CHUNK_ID` in a dry-run preview.
_CHUNK_MOVED_CTE = """\
WITH moved AS (
    SELECT link_id, src_ref_id, dst_ref_id, relation,
           CASE WHEN src_chunk_id = ANY(%(o)s::bigint[])
                THEN %(n)s::bigint ELSE src_chunk_id END AS s,
           CASE WHEN dst_chunk_id = ANY(%(o)s::bigint[])
                THEN %(n)s::bigint ELSE dst_chunk_id END AS d
      FROM links
     WHERE src_chunk_id = ANY(%(o)s::bigint[])
        OR dst_chunk_id = ANY(%(o)s::bigint[])
)
"""

#: A moved edge cannot land when its post-move tuple is a self-loop the
#: links CHECK forbids, or when it collapses onto an identical edge —
#: another pinned edge moving to the same tuple (the lower link_id
#: wins) or a live edge already holding it. A still-pinned ``x`` can
#: never false-match: it keeps a doomed chunk id on one end, which no
#: post-move value equals.
_CHUNK_MOVE_COLLIDES = """\
    (m.src_ref_id = m.dst_ref_id AND m.s IS NOT DISTINCT FROM m.d)
    OR EXISTS (SELECT 1 FROM moved k
                WHERE k.link_id < m.link_id
                  AND k.src_ref_id = m.src_ref_id
                  AND k.dst_ref_id = m.dst_ref_id
                  AND k.relation = m.relation
                  AND k.s IS NOT DISTINCT FROM m.s
                  AND k.d IS NOT DISTINCT FROM m.d)
    OR EXISTS (SELECT 1 FROM links x
                WHERE x.link_id <> m.link_id
                  AND x.src_ref_id = m.src_ref_id
                  AND x.dst_ref_id = m.dst_ref_id
                  AND x.relation = m.relation
                  AND x.src_chunk_id IS NOT DISTINCT FROM m.s
                  AND x.dst_chunk_id IS NOT DISTINCT FROM m.d)
"""


def _chunk_link_move_plan(
    conn: Connection, doomed_chunk_ids: list[int], new_chunk_id: int | None
) -> tuple[int, list[int]]:
    """The re-home's plan, read-only: ``(moved count, dropped link_ids)``.

    ``new_chunk_id`` is the replacement's real id on the write path or
    :data:`_PREVIEW_CHUNK_ID` in a dry-run preview — either way the
    collision predicate the write enforces is the one that runs, so a
    named drop is a drop the write will make.
    """
    row = conn.execute(
        _CHUNK_MOVED_CTE
        + ", drops AS (SELECT m.link_id FROM moved m WHERE "
        + _CHUNK_MOVE_COLLIDES
        + ") SELECT (SELECT count(*) FROM moved),"
        " (SELECT coalesce(array_agg(link_id), '{}') FROM drops)",
        {"o": doomed_chunk_ids, "n": new_chunk_id},
    ).fetchone()
    assert row is not None
    drops = [int(i) for i in row[1]]
    return int(row[0]) - len(drops), drops


#: ``_rehome_chunk_links`` re-plan bound for the racing-twin retry:
#: each attempt turns at least one would-be move into a reported drop,
#: so the loop converges — the bound only guards pathological churn.
_REHOME_ATTEMPTS = 4


def _rehome_chunk_links(
    conn: Connection, doomed_chunk_ids: list[int], new_chunk_id: int | None
) -> ChunkLinkRehome:
    """Re-home link endpoints pinned on doomed chunks (gr782951).

    ``links.src_chunk_id`` / ``links.dst_chunk_id`` are
    ``ON DELETE CASCADE``, so deleting a body chunk silently drops every
    edge scoped to it. Move each endpoint onto ``new_chunk_id`` — or
    de-ground it to ref-level (``NULL``) when the body is cleared
    outright — inside the caller's transaction.

    The re-point runs through the schema's internal door
    (``precis.trust_internal``, the ``precis_trust_body_guard`` /
    ``ingest.body_ops._restore_link_stamp`` pattern): a chunk re-home is
    bookkeeping — the edge asserts the same thing, so it keeps its own
    origin/confidence stamp instead of being restamped to the body
    writer's ``<origin>/hunch``, and a context-free rewrite no longer
    aborts on a version-1 edge. The door is set and reset around the one
    UPDATE, like ``_restore_link_stamp`` — the caller's transaction may
    run on, and a left-open door would cover its later guarded writes.
    The ``links_revision_*`` triggers still audit every re-point, and a
    version-1 edge moved under a converted context records a ``revise``
    act with its stamp held.

    A move that cannot land — a collapse onto an identical surviving
    edge under the ``NULLS NOT DISTINCT`` unique tuple, or a self-loop
    the CHECK forbids — is dropped first so it can never fail the
    rewrite. The report names the dropped link_ids and counts the
    ``evidence_anchors`` rows they take with them, so the caller's ack
    discloses the one loss the rewrite still makes.

    One residual race the check alone cannot close (review td784428):
    a concurrent ref-level ``add_link`` can claim the destination
    tuple between the plan's read and the UPDATE — its FK ``FOR KEY
    SHARE`` on the parent ref does not wait on the caller's
    ``FOR NO KEY UPDATE``, so a plain INSERT commits mid-rewrite. The
    ``links_endpoints_relation_idx`` insert then raises
    ``UniqueViolation`` where the documented behaviour is "drop and
    report". The UPDATE runs inside a savepoint for exactly this: on
    the violation the attempt rolls back, the re-plan reads the
    now-committed twin, the colliding pin lands in the drops, and the
    retry succeeds with the loss named.
    """
    params: dict[str, Any] = {"o": doomed_chunk_ids, "n": new_chunk_id}
    moved = 0
    dropped: list[int] = []
    evidence_lost = 0
    for _attempt in range(_REHOME_ATTEMPTS):
        moved, drops = _chunk_link_move_plan(conn, doomed_chunk_ids, new_chunk_id)
        if drops:
            # Lock the doomed edges before counting their evidence: an
            # ``evidence_anchors`` insert takes FOR KEY SHARE on the
            # link row, so the count can never miss an attach that
            # races the delete.
            conn.execute(
                "SELECT link_id FROM links WHERE link_id = ANY(%s::bigint[])"
                " FOR UPDATE",
                (drops,),
            )
            row = conn.execute(
                "SELECT count(*) FROM evidence_anchors "
                "WHERE link_id = ANY(%s::bigint[])",
                (drops,),
            ).fetchone()
            evidence_lost += int(row[0]) if row else 0
            conn.execute(
                "DELETE FROM links WHERE link_id = ANY(%s::bigint[])", (drops,)
            )
            dropped.extend(drops)
        try:
            with conn.transaction():  # savepoint — the retry's rewind
                conn.execute("SELECT set_config('precis.trust_internal', 'on', true)")
                conn.execute(
                    """
                    UPDATE links
                       SET src_chunk_id = CASE WHEN src_chunk_id = ANY(%(o)s::bigint[])
                                               THEN %(n)s::bigint ELSE src_chunk_id END,
                           dst_chunk_id = CASE WHEN dst_chunk_id = ANY(%(o)s::bigint[])
                                               THEN %(n)s::bigint ELSE dst_chunk_id END
                     WHERE src_chunk_id = ANY(%(o)s::bigint[])
                        OR dst_chunk_id = ANY(%(o)s::bigint[])
                    """,
                    params,
                )
                conn.execute("SELECT set_config('precis.trust_internal', '', true)")
        except UniqueViolation as exc:
            if exc.diag.constraint_name != "links_endpoints_relation_idx":
                raise
            continue
        return ChunkLinkRehome(
            moved=moved, dropped=tuple(dropped), evidence_lost=evidence_lost
        )
    raise Internal(
        "chunk-pinned edge re-home kept colliding with concurrent link "
        f"writes ({_REHOME_ATTEMPTS} attempts); the rewrite did not "
        "land — retry the edit"
    )


class ChunkStore:
    """Composed sub-store for block (chunk) ops — reached as
    ``store.chunks``. ChunkRow insert / get / list + lexical / semantic /
    fused search. Holds a reference to the shared
    :class:`~precis.store.core.StoreCore` (pool lifecycle) rather than
    its own pool; it makes no cross-domain calls, so the ``host``
    back-reference exists only for parity with the carve pattern."""

    def __init__(self, core: StoreCore, *, host: Store) -> None:
        self._core = core
        self._host = host

    @property
    def pool(self) -> ConnectionPool:
        return self._core.pool

    # -- helpers ------------------------------------------------------------

    def _replace_card_chunk(
        self,
        conn: Connection,
        *,
        ref_id: int,
        chunk_kind: str,
        text: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Replace a ref's single ``chunk_kind`` card chunk (delete +
        insert, so the embed/summary cascade re-runs). The shared write
        for every one-per-ref card: the ingest-time ``card_combined``
        (cad / structure / pcb) and the derived ``card_description``
        (``workers/card_describe.py``). ``chunks (ref_id, ord)`` is
        UNIQUE, so each card kind owns a fixed negative ord — the kind
        must be a key of :data:`_CARD_KIND_ORD`."""
        ord_ = _CARD_KIND_ORD.get(chunk_kind)
        if ord_ is None:
            raise ValueError(
                f"_replace_card_chunk wants a known card_* kind, got {chunk_kind!r}"
            )
        # Explicit for auditability — every caller already runs this inside
        # ``self.tx()``, so this nests as a savepoint rather than opening a
        # fresh transaction; either way the DELETE+INSERT pair is atomic.
        with conn.transaction():
            conn.execute(
                "DELETE FROM chunks WHERE ref_id = %s AND chunk_kind = %s",
                (ref_id, chunk_kind),
            )
            conn.execute(
                "INSERT INTO chunks (ref_id, set_by, ord, chunk_kind, text, meta) "
                "VALUES (%s, 'agent', %s, %s, %s, %s)",
                (ref_id, ord_, chunk_kind, text, Jsonb(meta or {})),
            )

    def _replace_card_combined(
        self, conn: Connection, *, ref_id: int, card_text: str
    ) -> None:
        """Replace a ref's single ``card_combined`` search chunk — the
        ingest-time summary card, via :meth:`_replace_card_chunk`."""
        self._replace_card_chunk(
            conn, ref_id=ref_id, chunk_kind="card_combined", text=card_text
        )

    def _default_embedder_name(self, conn: Connection) -> str:
        """Resolve the registered default embedder name (FK target).

        The migration seeds exactly one row in ``embedders`` with
        ``is_default = TRUE`` (``bge-m3``); a partial unique index
        keeps that invariant. We resolve lazily on the assumption
        that the embedder set rarely changes during a process
        lifetime; callers that need it on a hot path can cache.
        """
        row = conn.execute(
            "SELECT name FROM embedders WHERE is_default = TRUE LIMIT 1"
        ).fetchone()
        if row is None:
            raise RuntimeError(
                "no default embedder registered — "
                "migrations/0001_initial.sql seeds bge-m3; check schema"
            )
        return str(row[0])

    # -- search (Phase 3 — v2 chunks/chunk_embeddings) ---------------------
    #
    # SELECT projection across all four search methods is:
    #
    #   row[:_BLOCK_END]          — chunk columns (matches _row_to_chunk;
    #                               embedding column projected as
    #                               NULL::vector or ce.vector, density
    #                               via correlated subquery on chunk_tags)
    #   row[_BLOCK_END:_REF_END]  — ref columns from _REFS_COLS_ALIASED
    #                               (ref_id-aliased-to-id, slug via
    #                               ref_identifiers, plus the v2-new
    #                               authors/year/retraction_*/pdf_* and
    #                               the Model A decay window)
    #   row[_SCORE_IDX]           — score (ts_rank for lexical, cosine
    #                               distance for semantic, RRF sum for
    #                               fused)
    #
    # Use :func:`_unpack_search_row` for the common shape; for variants
    # (e.g. distance→similarity inversion) index by the named constants
    # directly. Never hard-code the integers — adding a column to
    # ``_REFS_COLS_ALIASED`` should be a one-line change in _mappers.
    #
    # ord >= 0 excludes synthetic card chunks (cards are ref-level
    # introducers; agents searching for content don't want them in
    # the hit list).

    def count_chunks_lexical(
        self,
        *,
        q: str,
        lexical_info_out: dict[str, bool] | None = None,
        kind: str | None = None,
        kinds: list[str] | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        chunk_kinds: list[str] | None = None,
        distinct_refs: bool = False,
        totals_out: dict[str, int] | None = None,
        cap: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_speculative: bool = False,
    ) -> int:
        """Count chunks matching the lexical filter (no LIMIT unless ``cap``). Companion
        to :meth:`search_chunks_lexical` for the "N of K" header — same
        WHERE clause (noise-floor guard, ``card_kinds`` opt-in, and the
        ``DREAM:speculative`` / ``ORIGIN:wikipedia`` / ``STATUS:refuted``
        fences) so the header matches the search's exact universe: a
        fenced chunk that matches the query must not count toward a
        total it can never appear in (gr826274 — same mirror contract
        ``count_chunks_keywords`` already documents).
        ``include_speculative`` lifts the speculative fence exactly like
        the search legs' opt-in, for callers probing what the fence hid.
        ``lexical_info_out``
        receives ``or_fallback`` even when the retry also finds zero rows.
        ``or_skipped`` marks a strict miss where kind policy skipped the retry.
        Callers that omit it retain the integer-only count API.

        ``distinct_refs=True`` counts distinct *refs* with a match
        (``COUNT(DISTINCT c.ref_id)``) instead of matching chunks — the
        honest denominator for ref-grouped body-chunk search
        (:meth:`NumericRefHandler._best_body_hits`), where one ref's many
        chunks would otherwise over-state the result-row total.
        The optional totals_out receives both counts from the same scan.

        ``cap`` (with ``totals_out``) bounds the scan to ``cap + 1`` matching
        chunks: a broad query matching hundreds of thousands of chunks no
        longer pays a full-universe count (gr796551 — voice searches ran past
        10 s on it). When the cap is exceeded the counts are lower bounds and
        ``totals_out['capped']`` is 1; callers drop the "of K" denominator.

        ``kinds`` takes precedence over single ``kind`` (pass one or
        neither). ``since``/``until`` filter ``refs.created_at``, ``until``
        **exclusive**. Also serves the ``/drive`` "showing N of ~K"
        denominator.
        """
        # Optional metadata preserves the integer API while exposing the executed leg.
        count_expr = "count(DISTINCT c.ref_id)" if distinct_refs else "count(*)"
        if totals_out is not None:
            count_expr = "count(*), count(DISTINCT c.ref_id)"
        capped = cap is not None and totals_out is not None
        match_sql, match_params = _lexical_match(q, kind, kinds)
        source = _lexical_chunk_source(None, memory_substring=bool(match_params))
        clauses = [
            secret_fence("r", path="lexical_count"),
            "r.retired_at IS NULL",
            # Ghost-chunk guard: a retired draft chunk keeps its embedding +
            # tsv but must never surface in search — else a stale handle is
            # returned-yet-uneditable (gripe 49153). No-op for paper chunks
            # (never retired). Paired with _resolve_at's retired-anchor recovery.
            "c.retired_at IS NULL",
            _ord_card_clause(card_kinds),
            *_chunk_scope_clauses(chunk_kinds, None),
            match_sql,
            _CAST_SEARCH_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        params: list[Any] = [lexical_q(q), *match_params]
        if kinds is not None:
            params.append(list(kinds))
            clauses.append("r.kind = ANY(%s)")
        elif kind is not None:
            params.append(kind)
            clauses.append("r.kind = %s")
        if scope_ref_id is not None:
            params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        # The fences ``search_chunks_lexical`` applies — the count's
        # universe must mirror the search's, or a fenced chunk counts
        # toward a header total it can never appear in.
        if self._fence_speculative(tags, include_speculative):
            clauses.append(speculative_fence("r"))
        if self._fence_wiki(tags, kind):
            clauses.append(wiki_fence("r"))
        if self._fence_refuted(tags):
            clauses.append(refuted_fence("r"))
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")
        if since is not None:
            clauses.append("r.created_at >= %s")
            params.append(since)
        if until is not None:
            clauses.append("r.created_at < %s")
            params.append(until)
        if capped:
            sql = (
                "SELECT count(*), count(DISTINCT ref_id) FROM ("
                f"SELECT c.ref_id FROM {source}, "
                "websearch_to_tsquery('english', %s) qq(qq) "
                f"WHERE {' AND '.join(clauses)} LIMIT {int(cap or 0) + 1}) capped_m"
            )
        else:
            sql = (
                f"SELECT {count_expr} FROM {source}, "
                "websearch_to_tsquery('english', %s) qq(qq) "
                f"WHERE {' AND '.join(clauses)}"
            )
        from precis.store.pool import apply_checkout_budget

        retry = _or_retry(q, scope_ref_id, kind=kind if kinds is None else None)
        if lexical_info_out is not None:
            lexical_info_out["or_fallback"] = False
            lexical_info_out["or_skipped"] = False
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
            assert row is not None
            if (
                int(row[0]) == 0
                and not retry
                and lexical_info_out is not None
                and _or_retry(q, scope_ref_id)
            ):
                lexical_info_out["or_skipped"] = True
            if int(row[0]) == 0 and retry:
                if lexical_info_out is not None:
                    lexical_info_out["or_fallback"] = True
                # Mirror the OR retry in search_chunks_lexical —
                # this count IS that leg's universe for the "N of K"
                # header, so it must count the same rows. Re-derive
                # the remaining budget first — the retry would
                # otherwise inherit the checkout-time cap (gr664954).
                apply_checkout_budget(conn)
                row = conn.execute(
                    sql.replace(
                        "websearch_to_tsquery('english', %s)",
                        f"(SELECT {_OR_TSQUERY})",
                    ),
                    [q, *params[1:]],
                ).fetchone()
        assert row is not None
        if totals_out is not None:
            totals_out.update(chunks=int(row[0]), refs=int(row[1]))
            if capped and int(row[0]) > int(cap or 0):
                totals_out["capped"] = 1
            return totals_out["refs" if distinct_refs else "chunks"]
        return int(row[0])

    def count_chunks_keywords(
        self,
        *,
        terms: list[str],
        kind: str | None = None,
        kinds: list[str] | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        distinct_refs: bool = False,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
    ) -> int:
        """Count the same verbatim pool as :meth:`search_chunks_keywords`.

        The total includes all matching keyword hits and the shared phrase
        leg, which uses a capped TSV pool outside direct-scan scopes. No
        page limit applies to the count.

        The ``DREAM:speculative`` / ``ORIGIN:wikipedia`` / ``STATUS:refuted``
        fences and the ``after=``/``before=`` year-range predicate MUST
        mirror :meth:`search_chunks_keywords` exactly — omitting them
        (as a prior version of this method did) lets a fenced chunk
        that matches the keywords count toward the header total while
        never appearing in the results it's supposedly counting.

        ``terms`` mirrors :meth:`search_chunks_keywords`: lowercased,
        blank entries dropped; an all-blank list returns ``0`` (an
        empty ``@>`` would otherwise match every row — never what a
        count of "verbatim hits" should mean).

        ``distinct_refs`` counts distinct ``ref_id`` rather than chunk
        rows — for callers that report a ref-grouped total (paired with
        :meth:`count_chunks_lexical`'s ``distinct_refs``).
        """
        norm = [t.lower() for t in terms if t.strip()]
        if not norm:
            return 0
        pred, pred_params = _verbatim_pred(
            norm,
            scoped=_verbatim_backstop(scope_ref_id, include_ref_ids, kind, kinds),
        )
        count_expr = "count(DISTINCT c.ref_id)" if distinct_refs else "count(*)"
        clauses = [
            "r.retired_at IS NULL",
            "c.retired_at IS NULL",
            _ord_card_clause(card_kinds),
            pred,
            _CAST_SEARCH_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        params: list[Any] = list(pred_params)
        if kinds is not None:
            params.append(list(kinds))
            clauses.append("r.kind = ANY(%s)")
        elif kind is not None:
            params.append(kind)
            clauses.append("r.kind = %s")
        if scope_ref_id is not None:
            params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        clauses.append(secret_fence("r", path="search"))
        if self._fence_speculative(tags, include_speculative):
            clauses.append(speculative_fence("r"))
        if self._fence_wiki(tags, kind):
            clauses.append(wiki_fence("r"))
        if self._fence_refuted(tags):
            clauses.append(refuted_fence("r"))
        clauses.extend(_year_range_clauses(year_from, year_to))
        clauses.extend(_chunk_scope_clauses(chunk_kinds, None))
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")
        sql = (
            f"SELECT {count_expr} FROM chunks c "
            "JOIN refs r ON r.ref_id = c.ref_id "
            f"WHERE {' AND '.join(clauses)}"
        )
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        assert row is not None
        return int(row[0])

    def count_paper_yearless_matches(
        self,
        *,
        q: str,
        lexical_info_out: dict[str, bool] | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
    ) -> int:
        """Count distinct **papers** that match the lexical query but
        carry no ``year`` — the "omitted from a publish-date filter"
        heads-up. ``lexical_info_out`` reports the same ``or_fallback``
        flag as :meth:`count_chunks_lexical`. Lexical-only (a hard tsquery match) on purpose: it
        answers "papers your keywords hit that a year filter silently
        drops", so the agent doesn't read an empty year-range result as
        "nothing exists" when the real cause is missing metadata.
        """
        clauses = [
            secret_fence("r", path="yearless_count"),
            "r.retired_at IS NULL",
            "r.kind = 'paper'",
            "r.year IS NULL",
            "c.ord >= 0",
            "c.tsv @@ qq.qq",
            _CAST_SEARCH_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        params: list[Any] = [q]
        if scope_ref_id is not None:
            params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")
        sql = (
            "SELECT count(DISTINCT r.ref_id) FROM chunks c "
            "JOIN refs r ON r.ref_id = c.ref_id, "
            "websearch_to_tsquery('english', %s) qq(qq) "
            f"WHERE {' AND '.join(clauses)}"
        )
        from precis.store.pool import apply_checkout_budget

        if lexical_info_out is not None:
            lexical_info_out["or_fallback"] = False
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
            assert row is not None
            if int(row[0]) == 0 and _or_retry(q, scope_ref_id):
                if lexical_info_out is not None:
                    lexical_info_out["or_fallback"] = True
                # Same OR retry as search_chunks_lexical — the
                # notice counts the universe the leg actually searched.
                # Re-derive the remaining budget first (gr664954).
                apply_checkout_budget(conn)
                row = conn.execute(
                    sql.replace(
                        "websearch_to_tsquery('english', %s)",
                        f"(SELECT {_OR_TSQUERY})",
                    ),
                    params,
                ).fetchone()
        assert row is not None
        return int(row[0])

    @staticmethod
    def _fence_speculative(tags: list[str] | None, include_speculative: bool) -> bool:
        """Whether to apply the ``DREAM:speculative`` fence to a search.

        Fence by default. Lift it when the caller forces inclusion
        (``include_speculative=True``) or explicitly lists the
        ``DREAM:speculative`` tag in ``tags=`` — listing the control
        tag *is* the opt-in (gr690614 §Inspire: "surface
        on explicit ask").
        """
        if include_speculative:
            return False
        if tags and any(is_speculative_tag(t) for t in tags):
            return False
        return True

    @staticmethod
    def _fence_wiki(tags: list[str] | None, kind: str | None) -> bool:
        """Whether to apply the ``ORIGIN:wikipedia`` fence to a search.

        Fence by default so on-demand Wikipedia fetches stay out of
        default and cross-kind (``kind='*'``) results. Lift it for an
        explicit ``kind='wikipedia'`` scope (you're searching the wiki
        corpus on purpose) or when the caller lists the
        ``ORIGIN:wikipedia`` control tag in ``tags=`` — the opt-in
        mirrors ``DREAM:speculative``.
        """
        if kind == "wikipedia":
            return False
        if tags and any(is_wiki_tag(t) for t in tags):
            return False
        return True

    @staticmethod
    def _fence_refuted(tags: list[str] | None) -> bool:
        """Whether to apply the ``STATUS:refuted`` fence to a search.

        Fence by default so a rejected hypothesis (the do-not-repropose
        ledger, me690849 §"Refuted
        lifecycle") never resurfaces in default or cross-kind search.
        Lift it when the caller lists the ``STATUS:refuted`` control tag
        in ``tags=`` — the opt-in mirrors ``DREAM:speculative`` /
        ``ORIGIN:wikipedia``. ``search(kind='finding', status='refuted')``
        desugars to exactly this tag, so the fence lifts automatically
        for that shorthand.
        """
        if tags and any(is_refuted_tag(t) for t in tags):
            return False
        return True

    def search_chunks_lexical(
        self,
        *,
        q: str,
        kind: str | None = None,
        kinds: list[str] | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
        lexical_info_out: dict[str, bool] | None = None,
        prioritize_refs: bool = False,
        rare_refs_out: set[int] | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Lexical search over ``chunks.tsv``.

        Returns ``(block, ref, rank)`` tuples sorted by
        ``ts_rank_cd DESC``. Only live (non-deleted) refs and body
        chunks (``ord >= 0``) are considered — unless ``card_kinds`` opts
        the listed synthetic cards back in (see :func:`_ord_card_clause`).

        Chunks whose text strips to fewer than 4 characters are
        excluded — they're punctuation, section markers, or other
        formatting artefacts that pollute results with hits agents
        can't quote (MCP critic MAJOR #11).

        ``include_ref_ids`` is the ``cited=``/``hubbed=true`` inclusion
        mirror of ``exclude_ref_ids``: when not ``None`` (even an empty
        list — "restricted to zero sources" must match zero rows, not
        fall through to unfiltered), only chunks whose ``ref_id`` is in
        the set are returned.
        """
        if lexical_info_out is not None:
            lexical_info_out["or_fallback"] = False
        match_sql, match_params = _lexical_match(q, kind, kinds)
        clauses = [
            "r.retired_at IS NULL",
            # Ghost-chunk guard: a retired draft chunk keeps its embedding +
            # tsv but must never surface in search — else a stale handle is
            # returned-yet-uneditable (gripe 49153). No-op for paper chunks
            # (never retired). Paired with _resolve_at's retired-anchor recovery.
            "c.retired_at IS NULL",
            _ord_card_clause(card_kinds),
            match_sql,
            _CAST_SEARCH_EXCLUSION,
            _FAILURE_DETAIL_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        params: list[Any] = [q, *match_params]
        kd_clauses, kd_params = _kind_date_where(kinds, kind, created_from, created_to)
        clauses.extend(kd_clauses)
        params.extend(kd_params)
        if scope_ref_id is not None:
            params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        clauses.append(secret_fence("r", path="search"))
        if self._fence_speculative(tags, include_speculative):
            clauses.append(speculative_fence("r"))
        if self._fence_wiki(tags, kind):
            clauses.append(wiki_fence("r"))
        if self._fence_refuted(tags):
            clauses.append(refuted_fence("r"))
        clauses.extend(_year_range_clauses(year_from, year_to))
        clauses.extend(_chunk_scope_clauses(chunk_kinds, chunk_ids))
        if has_body is not None:
            from precis.store._body_predicate import has_body_sql

            # Correlated EXISTS, no params — safe under the fused leg's
            # double-splice of ``where_extra`` into both CTEs (same
            # discipline as the *_fence clauses).
            frag = has_body_sql("r")
            clauses.append(frag if has_body else f"NOT {frag}")
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")
        params.append(limit)
        params.append(offset)

        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        source = _lexical_chunk_source(
            kind if kinds is None else None, memory_substring=bool(match_params)
        )

        def _sql(tsquery_expr: str, *, promote_rare: bool = False) -> str:
            rank = f"ts_rank_cd(c.tsv, qq.qq, {LEX_RANK_NORMALIZATION})"
            if promote_rare:
                # The fraction stays below one, so a rare paper's tier
                # survives score-based resorting by the handler.
                rank = (
                    f"ts_rank_cd(c.tsv, qq.qq, {LEX_RANK_NORMALIZATION | 32}) "
                    "+ (c.ref_id = ANY(%s))::int"
                )
            source_sql = (
                f"FROM {source}, {tsquery_expr} qq(qq) WHERE {' AND '.join(clauses)}"
            )
            if prioritize_refs:
                # Select the best matching chunk per ref before paging,
                # so a long comment thread cannot crowd out other refs.
                return (
                    "SELECT * FROM ("
                    f"SELECT DISTINCT ON (r.ref_id) {proj}, {_REFS_COLS_ALIASED}, "
                    f"{rank} AS rank, COALESCE(r.prio, 5) AS search_priority, "
                    f"r.ref_id AS search_ref_id {source_sql} "
                    "ORDER BY r.ref_id, rank DESC, c.chunk_id ASC"
                    ") AS best "
                    "ORDER BY search_priority ASC, rank DESC, search_ref_id DESC "
                    "LIMIT %s OFFSET %s"
                )
            # Stable chunk tie-break keeps fused pages repeatable.
            return (
                "WITH ranked AS ("
                f"SELECT c.chunk_id, c.ref_id, {rank} AS rank {source_sql} "
                "ORDER BY rank DESC, c.chunk_id ASC LIMIT %s OFFSET %s"
                ") "
                f"SELECT {proj}, {_REFS_COLS_ALIASED}, ranked.rank "
                "FROM ranked JOIN chunks c ON c.chunk_id = ranked.chunk_id "
                "JOIN refs r ON r.ref_id = ranked.ref_id "
                "ORDER BY ranked.rank DESC, ranked.chunk_id ASC"
            )

        from precis.store.pool import apply_checkout_budget

        with self.pool.connection() as conn:
            rows = conn.execute(
                _sql("websearch_to_tsquery('english', %s)"), params
            ).fetchall()
            if not rows and _or_retry(
                q, scope_ref_id, kind=kind if kinds is None else None
            ):
                # Recall fallback (gr510534 scoped, gr614169 unscoped):
                # the AND tsquery missed — retry every term OR-ed. The
                # trigger is strict-universe emptiness, not page
                # emptiness: past the last strict hit OFFSET returns an
                # empty page while strict matches sit before it, and the
                # honest page is empty — OR rows there would resurface
                # chunks the earlier strict pages already outranked
                # (td615185). An offset=0 empty page already proves the
                # universe empty; a deeper page probes it without
                # LIMIT/OFFSET — the same EXISTS shape the fused leg's
                # unscoped guard runs.
                strict_empty = offset == 0
                if not strict_empty:
                    # The checkout's statement_timeout froze at checkout
                    # — re-derive the remaining budget or this probe
                    # inherits the stale cap (gr664954, td665127).
                    apply_checkout_budget(conn)
                    probe = conn.execute(
                        f"SELECT EXISTS(SELECT 1 FROM {source}, "
                        "websearch_to_tsquery('english', %s) qq(qq) "
                        f"WHERE {' AND '.join(clauses)})",
                        params[:-2],
                    ).fetchone()
                    assert probe is not None
                    strict_empty = not probe[0]
                if strict_empty:
                    if lexical_info_out is not None:
                        lexical_info_out["or_fallback"] = True
                    # Same re-derive before the retry itself — the AND
                    # leg (and the probe) already spent budget.
                    apply_checkout_budget(conn)
                    rare_refs: list[int] = []
                    if kind == "paper" and kinds is None and scope_ref_id is None:
                        rare_refs = _rare_paper_refs(conn, q)
                        if rare_refs_out is not None:
                            rare_refs_out.update(rare_refs)
                        apply_checkout_budget(conn)
                    rows = conn.execute(
                        _sql(f"(SELECT {_OR_TSQUERY})", promote_rare=bool(rare_refs)),
                        [*([rare_refs] if rare_refs else []), q, *params[1:]],
                    ).fetchall()
        unpacked = [_unpack_search_row(r) for r in rows]
        if search_trace.active():
            for rank, (block, ref, _score) in enumerate(unpacked, offset + 1):
                search_trace.observe(
                    search_trace.ref_handle(ref, block),
                    lexical_rank=rank,
                    fused_rank=rank,
                )
        return unpacked

    def search_chunks_keywords(
        self,
        *,
        terms: list[str],
        kind: str | None = None,
        kinds: list[str] | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Find keyword containment plus contiguous phrase matches.

        The indexed keyword leg requires all terms. The phrase leg scans
        a single ref, explicit ref set or memory corpus directly. Other
        searches check the phrase within the newest capped live TSV
        candidates (gr681521). This recovers phrases missing from KeyBERT
        while bounding text checks. Use literal mode for a substring
        search without the TSV prefilter. Shares lexical filters
        (kind/date/scope/tags/fences/year/chunk-scope/exclude).

        Terms are lowercased (KeyBERT stores lowercased; ILIKE is
        case-insensitive); empty ``terms`` returns nothing — an empty
        ``@>`` matches every row, never what a search wants. No relevance
        gradient (containment is all-or-nothing), so hits are ordered
        newest-chunk-first (``chunk_id`` DESC) and the score is a
        constant ``0.0``.
        """
        norm = [t.lower() for t in terms if t.strip()]
        if not norm:
            return []
        pred, pred_params = _verbatim_pred(
            norm,
            scoped=_verbatim_backstop(scope_ref_id, include_ref_ids, kind, kinds),
        )
        clauses = [
            "r.retired_at IS NULL",
            "c.retired_at IS NULL",
            _ord_card_clause(card_kinds),
            pred,
            _CAST_SEARCH_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        params: list[Any] = list(pred_params)
        kd_clauses, kd_params = _kind_date_where(kinds, kind, created_from, created_to)
        clauses.extend(kd_clauses)
        params.extend(kd_params)
        if scope_ref_id is not None:
            params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        clauses.append(secret_fence("r", path="search"))
        if self._fence_speculative(tags, include_speculative):
            clauses.append(speculative_fence("r"))
        if self._fence_wiki(tags, kind):
            clauses.append(wiki_fence("r"))
        if self._fence_refuted(tags):
            clauses.append(refuted_fence("r"))
        clauses.extend(_year_range_clauses(year_from, year_to))
        clauses.extend(_chunk_scope_clauses(chunk_kinds, chunk_ids))
        if has_body is not None:
            from precis.store._body_predicate import has_body_sql

            # Correlated EXISTS, no params — safe under the fused leg's
            # double-splice of ``where_extra`` into both CTEs (same
            # discipline as the *_fence clauses).
            frag = has_body_sql("r")
            clauses.append(frag if has_body else f"NOT {frag}")
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")
        params.append(limit)
        params.append(offset)

        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        source = _lexical_chunk_source(None, memory_substring=_memory_only(kind, kinds))
        sql = (
            f"SELECT {proj}, {_REFS_COLS_ALIASED}, 0.0::float AS rank "
            f"FROM {source} "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY c.chunk_id DESC LIMIT %s OFFSET %s"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_unpack_search_row(r) for r in rows]

    def search_chunks_literal(
        self,
        *,
        q: str,
        kind: str | None = None,
        kinds: list[str] | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Exact substring search — chunks whose ``text`` contains ``q``
        literally (``ILIKE '%' || q || '%'`` with ``%``/``_``/``\\``
        escaped, gr503537). The ``search(mode='literal')`` leg: the "is
        this exact string still anywhere" hunt — a filename, a flag
        spelling, a sha — that neither stemmed FTS nor the
        ``mode='verbatim'`` keyword-containment leg answers. Shares every
        filter with the other legs (kind/date/scope/tags/fences/year/
        chunk-scope/exclude). No relevance gradient: newest chunk first,
        score constant ``0.0``. A blank ``q`` returns nothing — ``%%``
        would otherwise match every row.
        """
        needle = q.strip()
        if not needle:
            return []
        clauses, params = self._literal_search_where(
            needle,
            kind=kind,
            kinds=kinds,
            created_from=created_from,
            created_to=created_to,
            scope_ref_id=scope_ref_id,
            tags=tags,
            exclude_tags=exclude_tags,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            include_speculative=include_speculative,
            year_from=year_from,
            year_to=year_to,
            chunk_kinds=chunk_kinds,
            chunk_ids=chunk_ids,
            card_kinds=card_kinds,
            has_body=has_body,
        )
        params.append(limit)
        params.append(offset)

        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        sql = (
            f"SELECT {proj}, {_REFS_COLS_ALIASED}, 0.0::float AS rank "
            "FROM chunks c "
            "JOIN refs r ON r.ref_id = c.ref_id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY c.chunk_id DESC LIMIT %s OFFSET %s"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_unpack_search_row(r) for r in rows]

    def count_chunks_literal(
        self,
        *,
        q: str,
        kind: str,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        card_kinds: tuple[str, ...] | None = None,
        chunk_kinds: list[str] | None = None,
    ) -> int:
        """Count distinct refs in the literal search pool before pagination."""
        needle = q.strip()
        if not needle:
            return 0
        clauses, params = self._literal_search_where(
            needle,
            kind=kind,
            tags=tags,
            exclude_tags=exclude_tags,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            include_speculative=include_speculative,
            card_kinds=card_kinds,
            chunk_kinds=chunk_kinds,
        )
        sql = (
            "SELECT count(DISTINCT c.ref_id) FROM chunks c "
            "JOIN refs r ON r.ref_id = c.ref_id "
            f"WHERE {' AND '.join(clauses)}"
        )
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        assert row is not None
        return int(row[0])

    def _literal_search_where(
        self,
        needle: str,
        *,
        kind: str | None = None,
        kinds: list[str] | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
    ) -> tuple[list[str], list[Any]]:
        pattern = _ilike_contains(needle)
        clauses = [
            "r.retired_at IS NULL",
            "c.retired_at IS NULL",
            _ord_card_clause(card_kinds),
            "c.text ILIKE %s ESCAPE '\\'",
            _CAST_SEARCH_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        params: list[Any] = [pattern]
        kd_clauses, kd_params = _kind_date_where(kinds, kind, created_from, created_to)
        clauses.extend(kd_clauses)
        params.extend(kd_params)
        if scope_ref_id is not None:
            params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        clauses.append(secret_fence("r", path="search"))
        if self._fence_speculative(tags, include_speculative):
            clauses.append(speculative_fence("r"))
        if self._fence_wiki(tags, kind):
            clauses.append(wiki_fence("r"))
        if self._fence_refuted(tags):
            clauses.append(refuted_fence("r"))
        clauses.extend(_year_range_clauses(year_from, year_to))
        clauses.extend(_chunk_scope_clauses(chunk_kinds, chunk_ids))
        if has_body is not None:
            from precis.store._body_predicate import has_body_sql

            frag = has_body_sql("r")
            clauses.append(frag if has_body else f"NOT {frag}")
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")
        return clauses, params

    def search_chunks_semantic(
        self,
        *,
        query_vec: list[float],
        kind: str | None = None,
        kinds: list[str] | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        max_distance: float | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Cosine-distance semantic search via ``chunk_embeddings``.

        Returns ``(block, ref, distance)`` tuples sorted by distance
        ASC. Excludes chunks that have no embedding under the
        default embedder, chunks with ``ord < 0`` (synthetic cards),
        and chunks whose text strips to <4 characters. ``card_kinds``
        opts the listed cards back in (see :func:`_ord_card_clause`) so
        a paper's embedded ``card_combined`` is reachable by semantic
        title/meta search.

        ``max_distance`` is a relevance floor on the cosine distance
        column. Without it, a nonsense query still returns the top-K
        closest embedded chunks. Pass ``max_distance=None`` to opt
        out (exploration queries that want the closest match
        regardless of similarity).
        """
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)

        clauses = [
            "r.retired_at IS NULL",
            "c.retired_at IS NULL",  # ghost-chunk guard (gripe 49153)
            _ord_card_clause(card_kinds),
            "ce.vector IS NOT NULL",
            "ce.status = 'ok'",
            _CAST_SEARCH_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        where_params: list[Any] = []
        kd_clauses, kd_params = _kind_date_where(kinds, kind, created_from, created_to)
        clauses.extend(kd_clauses)
        where_params.extend(kd_params)
        if scope_ref_id is not None:
            where_params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            where_params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            where_params.extend(ex_params)
        clauses.append(secret_fence("r", path="search"))
        if self._fence_speculative(tags, include_speculative):
            clauses.append(speculative_fence("r"))
        if self._fence_wiki(tags, kind):
            clauses.append(wiki_fence("r"))
        if self._fence_refuted(tags):
            clauses.append(refuted_fence("r"))
        clauses.extend(_year_range_clauses(year_from, year_to))
        clauses.extend(_chunk_scope_clauses(chunk_kinds, chunk_ids))
        if has_body is not None:
            from precis.store._body_predicate import has_body_sql

            # Correlated EXISTS, no params — safe under the fused leg's
            # double-splice of ``where_extra`` into both CTEs (same
            # discipline as the *_fence clauses).
            frag = has_body_sql("r")
            clauses.append(frag if has_body else f"NOT {frag}")
        if exclude_ref_ids:
            where_params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            where_params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")

        # The relevance floor filters OUTSIDE the ordered ANN subquery. The
        # nearest ``limit + offset`` rows are a distance-ordered prefix, so
        # cutting them at ``max_distance`` returns exactly the rows the
        # in-scan predicate would. Measured on prod 2026-10-03 (a finding
        # recall under strict_order iterative scan): in-scan 12-14 s vs
        # outside 0.1 s for identical rows, in three paired runs just
        # after a deploy. Twenty minutes later both took ~0.1-0.2 s. So
        # the in-scan form has a slow tail under load, and this form
        # costs nothing when the box is quiet.
        tracing = search_trace.active()
        outer_where = ""
        distance_params: list[Any] = []
        if max_distance is not None and not tracing:
            outer_where = "WHERE s.dist < %s "
            distance_params = [float(max_distance)]

        qv = _vec_param(query_vec)
        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        body = (
            "FROM chunks c "
            "JOIN refs r ON r.ref_id = c.ref_id "
            "JOIN chunk_embeddings ce "
            "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
            f"WHERE {' AND '.join(clauses)}"
        )
        with self.pool.connection() as conn:
            route, route_kind = _ann_route(conn, kind, kinds)
            core, order_vec = _ann_core_sql(
                route,
                route_kind,
                select=f"{proj}, {_REFS_COLS_ALIASED}",
                body=body,
                dist="dist",
            )
            params: list[Any] = [
                qv,
                embedder,
                *where_params,
                *([qv] if order_vec else []),
                limit + offset,
                *distance_params,
                0 if tracing else offset,
            ]
            sql = f"SELECT * FROM ({core}) s {outer_where}ORDER BY s.dist ASC OFFSET %s"
            _prepare_filtered_ann(conn, limit + offset)
            rows = conn.execute(sql, params).fetchall()
        unpacked = [_unpack_search_row(r) for r in rows]
        if tracing:
            kept = []
            for rank, (block, ref, distance) in enumerate(unpacked, 1):
                cut = (
                    "corpus-floor"
                    if max_distance is not None and not distance < max_distance
                    else None
                )
                search_trace.observe(
                    search_trace.ref_handle(ref, block),
                    semantic_distance=distance,
                    fused_rank=rank,
                    cut=cut,
                )
                if cut is None:
                    kept.append((block, ref, distance))
            return kept[offset:]
        return unpacked

    def search_chunks_fused(
        self,
        *,
        q: str,
        query_vec: list[float] | None = None,
        kind: str | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        k: int = 60,
        max_distance: float | None = None,
        semantic_only_max_distance: float | None = None,
        semantic_only_cut: bool = False,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
        fold_info_out: dict[int, tuple[float | None, bool]] | None = None,
        lexical_info_out: dict[str, bool] | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Hybrid search via reciprocal rank fusion over lex + sem.

        If ``query_vec`` is None, falls back to lexical-only and
        returns tuples in the same shape (so callers don't branch).

        Score: ``1/(k + lex_rank) + 1/(k + sem_rank)``. Higher is
        better. ``k=60`` is the standard RRF constant.

        ``offset`` (default 0) skips the first N fused rows for
        pagination. The inner CTEs widen by ``offset`` to keep enough
        candidates for the outer LIMIT/OFFSET slice to be populated.

        ``semantic_only_max_distance`` (gr513663) is a second, stricter
        floor applied to hits the lexical leg never corroborated:
        ``max_distance`` bounds the whole semantic candidate pool, while
        this bounds the rows that reached the page on embedding closeness
        alone. Without it the nearest thing in a small kind ranks as a
        confident match even when it shares no term with the query.
        ``None`` (default) keeps the pre-gr513663 behaviour. A hit that
        also matched lexically is never floor-cut.

        ``fold_info_out`` (gr514956) — when a dict is passed, it is
        cleared and populated with ``{chunk_id: (sem_distance,
        corroborated)}`` for every returned row: the hit's ``sem`` leg
        distance (``None`` when the semantic leg never saw it — a
        lex-only hit) and whether any lexical leg corroborated it
        (strict-AND ``lex``, the ``lex_any`` OR retry, or a
        partial-term OR match for multi-word queries). The rendered
        result fold reads this to hide — not drop — weak uncorroborated
        rows; ``semantic_only_max_distance`` uses the same corroboration
        definition for its hard cut.

        ``semantic_only_cut`` applies the shared query-relative gap policy
        before pagination, retaining the bounded pre-cut pool for traces.
        The fixed per-kind fallback is opt-in for one release.

        ``card_kinds`` opts the listed synthetic cards back into both
        legs (see :func:`_ord_card_clause`).

        When the strict AND tsquery matches nothing, the lex leg gains
        a ``lex_any`` sibling re-running the same terms OR-ed (gr510534
        scoped, gr614169 unscoped): a natural-language question's
        content terms spread over different chunks, so the leg was
        absent exactly when the query was long. Strict matches keep
        their ordering untouched — the fallback only fills an empty
        leg.
        """
        if lexical_info_out is not None:
            lexical_info_out["or_fallback"] = False
        if query_vec is None:
            rows = self.search_chunks_lexical(
                q=q,
                kind=kind,
                scope_ref_id=scope_ref_id,
                tags=tags,
                limit=limit,
                offset=offset,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                include_speculative=include_speculative,
                year_from=year_from,
                year_to=year_to,
                chunk_kinds=chunk_kinds,
                chunk_ids=chunk_ids,
                card_kinds=card_kinds,
                has_body=has_body,
                lexical_info_out=lexical_info_out,
            )
            # A pure-lexical row is corroborated by definition and has no
            # semantic distance — callers folding on ``fold_info_out``
            # must not mistake the degraded leg for uncorroborated hits.
            if fold_info_out is not None:
                fold_info_out.clear()
                for block, _ref, _s in rows:
                    fold_info_out[block.id] = (None, True)
            return rows

        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)

        clauses = [
            "r.retired_at IS NULL",
            "c.retired_at IS NULL",  # ghost-chunk guard (gripe 49153)
            _ord_card_clause(card_kinds),
            _CAST_SEARCH_EXCLUSION,
            *_chunk_noise_clauses(text_alias="c.text"),
        ]
        params: list[Any] = []
        if kind is not None:
            params.append(kind)
            clauses.append("r.kind = %s")
        if scope_ref_id is not None:
            params.append(scope_ref_id)
            clauses.append("c.ref_id = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        # ``params`` is spliced twice into ``full_params`` (once per CTE),
        # so the bound values here stay aligned with the double-spliced
        # ``where_extra`` fragment.
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        clauses.append(secret_fence("r", path="search"))
        if self._fence_speculative(tags, include_speculative):
            # Parameterless clause — safe under the double-splice of
            # ``where_extra`` into both the lex and sem CTEs below.
            clauses.append(speculative_fence("r"))
        if self._fence_wiki(tags, kind):
            # Likewise parameterless — safe under the double-splice.
            clauses.append(wiki_fence("r"))
        if self._fence_refuted(tags):
            # Likewise parameterless — safe under the double-splice.
            clauses.append(refuted_fence("r"))
        # Year + chunk-scope predicates are int/validated-literal
        # (parameterless) for the same double-splice safety — see
        # ``_year_range_clauses`` / ``_chunk_scope_clauses``.
        clauses.extend(_year_range_clauses(year_from, year_to))
        clauses.extend(_chunk_scope_clauses(chunk_kinds, chunk_ids))
        if has_body is not None:
            from precis.store._body_predicate import has_body_sql

            # Correlated EXISTS, no params — safe under the fused leg's
            # double-splice of ``where_extra`` into both CTEs (same
            # discipline as the *_fence clauses).
            frag = has_body_sql("r")
            clauses.append(frag if has_body else f"NOT {frag}")
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("c.ref_id <> ALL(%s)")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("c.ref_id = ANY(%s)")

        where_extra = (" AND " + " AND ".join(clauses)) if clauses else ""

        # Relevance floor outside the ordered ANN subquery, as in
        # search_chunks_semantic (same rows; the in-scan form showed a
        # 12-14 s tail under post-deploy load).
        sem_outer_where = ""
        if max_distance is not None:
            sem_outer_where = "WHERE x.d < %s"

        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        # OR-ed lexical fallback (gr510534 scoped, gr614169 unscoped):
        # ``lex_any`` re-runs the same terms OR-ed, but only when ``lex``
        # is empty, so strict matches keep their ordering untouched.
        # Scoped emits the leg unconditionally — one ref's candidate set
        # is small. Unscoped first probes the strict leg's own predicate
        # with EXISTS: an unguarded ``lex_any`` would scan every
        # OR-matched chunk in the corpus on every multi-word query, hit
        # or not; the common case (AND hit) pays one early-exiting index
        # probe and emits SQL identical to no fallback at all.
        # ``semantic_only_cut`` marks the no-human recall paths, which
        # keep the retry for memory too (see :func:`_or_retry`).
        or_leg = _or_retry(q, scope_ref_id, kind=kind, machine_recall=semantic_only_cut)
        match_sql, match_params = _lexical_match(q, kind, None)
        lexical_source = _lexical_chunk_source(
            kind, memory_substring=bool(match_params)
        )
        from precis.store.pool import apply_checkout_budget

        rare_refs: list[int] = []
        with self.pool.connection() as conn:
            route, route_kind = _ann_route(conn, kind, None)
            if or_leg and (scope_ref_id is None or lexical_info_out is not None):
                # Second statement on this checkout (the gate read ran
                # first) — re-derive the remaining budget or it
                # inherits the checkout-time cap (gr664954, td665127).
                apply_checkout_budget(conn)
                row = conn.execute(
                    f"SELECT EXISTS(SELECT 1 FROM {lexical_source}, "
                    "websearch_to_tsquery('english', %s) qq(qq) "
                    f"WHERE {match_sql}{where_extra})",
                    [lexical_q(q), *match_params, *params],
                ).fetchone()
                assert row is not None
                or_leg = not bool(row[0])
            if or_leg and kind == "paper" and scope_ref_id is None:
                apply_checkout_budget(conn)
                rare_refs = _rare_paper_refs(conn, q)
        if lexical_info_out is not None:
            lexical_info_out["or_fallback"] = or_leg
        sem_where = where_extra
        sem_params = params
        if semantic_exclude_ref_ids:
            sem_where += " AND c.ref_id <> ALL(%s)"
            sem_params = [*params, semantic_exclude_ref_ids]
        sem_core, order_vec = _ann_core_sql(
            route,
            route_kind,
            select="c.chunk_id AS cid",
            body=(
                "FROM chunks c "
                "JOIN refs r ON r.ref_id = c.ref_id "
                "JOIN chunk_embeddings ce "
                "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
                f"WHERE ce.vector IS NOT NULL AND ce.status = 'ok'{sem_where}"
            ),
            dist="d",
        )
        lex_any_cte = ""
        lex_any_union = ""
        lex_any_score = ""
        if or_leg:
            rare_tier = "NOT (c.ref_id = ANY(%s))" if rare_refs else "false"
            lex_any_cte = f"""lex_any AS (
                SELECT cid, row_number() OVER (ORDER BY tier, score DESC, cid) AS rnk
                FROM (
                    SELECT c.chunk_id AS cid, {rare_tier} AS tier,
                           ts_rank_cd(c.tsv, oq.oq, {LEX_RANK_NORMALIZATION}) AS score
                    FROM {lexical_source}, (SELECT {_OR_TSQUERY}) oq(oq)
                    WHERE c.tsv @@ oq.oq
                          {where_extra}
                          AND NOT EXISTS (SELECT 1 FROM lex)
                    ORDER BY tier, score DESC, cid
                    LIMIT %s
                ) candidates
            ),
            """
            lex_any_union = "SELECT cid FROM lex_any\n                    UNION\n                    "
            lex_any_score = (
                "+ coalesce(\n"
                "                           1.0 / (%s + (SELECT rnk FROM lex_any a WHERE a.cid = u.cid)),\n"
                "                           0\n"
                "                       )\n                       "
            )

        # gr514956: corroboration also counts a partial-term (OR) match.
        # A multi-word natural-language query whose terms land in
        # different chunks leaves the strict-AND ``lex`` leg empty, so
        # without this every sem-only hit reads as uncorroborated and the
        # floor/fold degrades into a pure distance cut (the Opus review's
        # "marine cloud brightening MCB cost benefit TEA" case). Probed on
        # the outer row's own ``c.tsv`` — per output row, no extra
        # candidate leg — so it can never change the fused ranking.
        or_corrob = _or_corroborates(q)
        or_exists = f"OR c.tsv @@ (SELECT {_OR_TSQUERY}) " if or_corrob else ""
        corrob_expr = (
            "EXISTS (SELECT 1 FROM lex l2 WHERE l2.cid = fused.cid) "
            + (
                "OR EXISTS (SELECT 1 FROM lex_any a2 WHERE a2.cid = fused.cid) "
                if or_leg
                else ""
            )
            + or_exists
        )

        # Observe the bounded pre-cut pool in this query, not a second
        # retrieval. RRF still reads the filtered sem leg, so rejected
        # neighbours never contribute a score; the original page is cut below.
        tracing = search_trace.active()
        collect_pool = tracing or semantic_only_cut
        # gr513663: the semantic-only floor drops fused rows no lexical
        # leg corroborated once their distance clears the stricter bar.
        # ``lex_any`` counts as corroboration too — it is still a term
        # match, just OR-ed instead of AND-ed (gr510534). A lex-only row
        # has no ``sem`` entry at all; ``NULL <= %s`` drops nothing since
        # its EXISTS disjunct is already true. The boundary is inclusive
        # (``d <= t`` keeps) so a hit at exactly the threshold survives —
        # the rendered fold hides ``d > t`` only, and the two must agree
        # (gr514956 review).
        sem_only_where = ""
        if semantic_only_max_distance is not None and not collect_pool:
            sem_only_where = (
                f"WHERE ({corrob_expr}"
                "OR (SELECT s2.d FROM sem s2 WHERE s2.cid = fused.cid) <= %s)"
            )

        # gr514956: the render fold needs each row's sem-leg distance and
        # corroboration verdict to decide what hides behind the cursor.
        fold_cols = ""
        if fold_info_out is not None or collect_pool:
            fold_cols = (
                ", (SELECT s3.d FROM sem s3 WHERE s3.cid = fused.cid) AS sem_d"
                f", ({corrob_expr}) AS corroborated"
            )
        # Canon pre-pass (gr548267): refs with an ``instance-of`` edge into a
        # hit taxon get a soft bonus on the fused score — never a filter. The
        # id array is the one bound parameter, placed where the fused CTE's
        # ``k`` constants end (see the param sequence below). Inactive, the
        # SQL text is the pre-canon text exactly.
        canon_ids = boost_ref_ids()
        score_sql = "fused.score"
        if canon_ids:
            score_sql += (
                f" + CASE WHEN c.ref_id = ANY(%s) THEN {float(RANK_BONUS)!r} ELSE 0 END"
            )
        if rare_refs:
            # RRF contributes at most two live legs for each hit.
            score_sql += (
                f" + CASE WHEN c.ref_id = ANY(%s) THEN {2.0 / (k + 1)!r} ELSE 0 END"
            )
        trace_cols = ""
        if collect_pool:
            lex_rank = "(SELECT l.rnk FROM lex l WHERE l.cid = fused.cid)"
            if or_leg:
                lex_rank = (
                    f"coalesce({lex_rank}, "
                    "(SELECT a.rnk FROM lex_any a WHERE a.cid = fused.cid))"
                )
            trace_cols = (
                f", {lex_rank} AS lexical_rank"
                ", (SELECT s.d FROM sem_raw s WHERE s.cid = fused.cid) AS raw_d"
            )
        sem_input = "sem_raw" if collect_pool else f"({sem_core})"
        sem_raw_cte = f"sem_raw AS ({sem_core})," if collect_pool else ""
        sem_union = "sem_raw" if collect_pool else "sem"
        outer_page = "" if collect_pool else "LIMIT %s OFFSET %s"
        sql = f"""
            WITH lex AS (
                SELECT cid, row_number() OVER (ORDER BY score DESC, cid) AS rnk
                FROM (
                    SELECT c.chunk_id AS cid,
                           ts_rank_cd(c.tsv, qq.qq, {LEX_RANK_NORMALIZATION}) AS score
                    FROM {lexical_source}, websearch_to_tsquery('english', %s) qq(qq)
                    WHERE {match_sql}
                          {where_extra}
                    ORDER BY score DESC, cid
                    LIMIT %s
                ) candidates
            ),
            {lex_any_cte}{sem_raw_cte}sem AS (
                SELECT x.cid, x.d, row_number() OVER (ORDER BY x.d ASC) AS rnk
                FROM {sem_input} x
                {sem_outer_where}
            ),
            fused AS (
                SELECT cid,
                       coalesce(
                           1.0 / (%s + (SELECT rnk FROM lex l WHERE l.cid = u.cid)),
                           0
                       )
                       {lex_any_score}+ coalesce(
                           1.0 / (%s + (SELECT rnk FROM sem s WHERE s.cid = u.cid)),
                           0
                       ) AS score
                FROM (
                    SELECT cid FROM lex
                    UNION
                    {lex_any_union}SELECT cid FROM {sem_union}
                ) u
            )
            SELECT {proj}, {_REFS_COLS_ALIASED}, {score_sql} AS search_score{fold_cols}{trace_cols}
            FROM fused
            JOIN chunks c ON c.chunk_id = fused.cid
            JOIN refs r ON r.ref_id = c.ref_id
            {sem_only_where}
            ORDER BY search_score DESC
            {outer_page}
        """

        # Widen the inner CTE LIMITs by ``offset`` so the outer fused
        # ORDER BY ... LIMIT/OFFSET has enough rows to slice from.
        # Without this, page=2 (offset=10) on a query with exactly 10
        # lex hits + 10 sem hits would return nothing because both
        # CTEs are capped at limit=10.
        inner_limit = limit + offset

        # Param construction sequence:
        #   lex: q + optional literal pattern + WHERE params + inner_limit
        #   lex_any (OR fallback only): [rare refs] + q + WHERE params + inner_limit
        #   sem: query_vec + embedder + WHERE params
        #        + query_vec (unless the exact route) + inner_limit
        #        + [optional: max_distance]
        #   fused: k + [k] + k
        #   outer: [canon ids] + [rare refs] + [optional: q for fold]
        #          + [optional: semantic_only_max_distance] + limit + offset
        full_params: list[Any] = []
        full_params.append(lexical_q(q))
        full_params.extend(match_params)
        full_params.extend(params)
        qv = _vec_param(query_vec)
        full_params.append(inner_limit)
        if or_leg:
            if rare_refs:
                full_params.append(rare_refs)
            full_params.append(q)
            full_params.extend(params)
            full_params.append(inner_limit)
        full_params.append(qv)
        full_params.append(embedder)
        full_params.extend(sem_params)
        if order_vec:
            full_params.append(qv)
        full_params.append(inner_limit)
        if max_distance is not None:
            full_params.append(float(max_distance))
        full_params.extend([k] * (3 if or_leg else 2))
        if canon_ids:
            full_params.append(canon_ids)
        if rare_refs:
            full_params.append(rare_refs)
        if (fold_info_out is not None or collect_pool) and or_corrob:
            full_params.append(q)
        if semantic_only_max_distance is not None and not collect_pool:
            if or_corrob:
                full_params.append(q)
            full_params.append(float(semantic_only_max_distance))
        if not collect_pool:
            full_params.append(limit)
            full_params.append(offset)

        with self.pool.connection() as conn:
            _prepare_filtered_ann(conn, inner_limit)
            db_rows: list[tuple[Any, ...]] = conn.execute(sql, full_params).fetchall()
        unpacked = [_unpack_search_row(r) for r in db_rows]
        if collect_pool:
            threshold = semantic_only_max_distance
            if semantic_only_cut:
                threshold = semantic_fold_distance(
                    kind, (raw[_SCORE_IDX + 4] for raw in db_rows)
                )
            kept_rows = []
            kept_hits = []
            for rank, (raw, hit) in enumerate(zip(db_rows, unpacked, strict=True), 1):
                block, ref, _score = hit
                sem_d, corroborated, lex_rank, raw_d = raw[_SCORE_IDX + 1 :]
                cut = None
                if lex_rank is None and sem_d is None:
                    cut = "corpus-floor"
                elif (
                    threshold is not None
                    and not corroborated
                    and raw_d is not None
                    and raw_d > threshold
                ):
                    cut = (
                        "gap"
                        if semantic_only_cut and not fixed_floors_enabled()
                        else "fold"
                    )
                search_trace.observe(
                    search_trace.ref_handle(ref, block),
                    lexical_rank=int(lex_rank) if lex_rank is not None else None,
                    semantic_distance=float(raw_d) if raw_d is not None else None,
                    fused_rank=rank,
                    cut=cut,
                )
                if cut is None:
                    kept_rows.append(raw)
                    kept_hits.append(hit)
            db_rows = kept_rows[offset : offset + limit]
            unpacked = kept_hits[offset : offset + limit]
        if fold_info_out is not None:
            fold_info_out.clear()
            for raw, (block, _ref, _s) in zip(db_rows, unpacked, strict=True):
                sem_d = raw[_SCORE_IDX + 1]
                fold_info_out[block.id] = (
                    float(sem_d) if isinstance(sem_d, (int, float)) else None,
                    bool(raw[_SCORE_IDX + 2]),
                )
        return unpacked

    def search_chunks_multi(
        self,
        *,
        q_texts: list[str],
        query_vecs: list[list[float]],
        mode: str | None = None,
        kind: str | None = None,
        kinds: list[str] | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        k: int = 60,
        max_distance: float | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
        per_paper: int | None = None,
        prefer_body: bool = False,
        pool_per_leg: int = 80,
        ref_counts_out: dict[int, int] | None = None,
        legs_out: dict[int, dict[str, tuple[int, float]]] | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Multi-leg reciprocal-rank fusion for broad/high-recall
        retrieval. Generalises :meth:`search_chunks_fused` (one lexical +
        one semantic leg) to *N* legs: each ``q_texts`` entry runs a
        lexical leg, each ``query_vecs`` entry a semantic leg, then
        per-leg ranked lists are RRF-fused into one ordering. A chunk
        surfacing across several query phrasings/HyDE answers accumulates
        contributions and wins — robustness to formulation the
        single-query path lacks.

        Fusion is application-level: every leg reuses the tested
        single-leg SQL (:meth:`search_chunks_lexical`/
        :meth:`search_chunks_semantic`) rather than a hand-rolled N-CTE
        query. Each leg over-fetches a pool for the fusion to re-rank
        before the outer ``offset``/``limit`` slice.

        ``mode`` mirrors the single-path dispatcher (``'lexical'``:
        ``q_texts`` legs only; ``'semantic'``: ``query_vecs`` only;
        ``'hybrid'``/``None``: both — degrading to lexical-only with no
        usable vectors, same contract as the single path).

        ``per_paper`` optionally caps hits per ref in the fused result
        (diversity knob); ``None`` disables it. The collapse runs after
        the per-leg chunk pool is built, so when it is set the legs
        re-run with a widened pool (bounded by ``_MULTI_POOL_*``) until
        the collapsed list can fill the ``offset + limit`` window or
        the pool is exhausted.
        ``prefer_body`` drops synthetic cards for refs with body hits in
        the fused candidate pool before capping/paging. Opt-in so callers
        that rank cards as evidence keep their existing ordering. Neither
        option applies to the verbatim keyword path.

        ``ref_counts_out`` — when a dict is passed, it is cleared and
        populated with each ref's fused-candidate count *before* the
        ``per_paper`` cap and the ``offset``/``limit`` slice (but after
        ``prefer_body`` card-dropping): the paper-row view's per-row
        "more" counter — "how many hits did this ref have in the pool
        beyond the one shown". Counts are pool-bounded, not corpus-exact:
        a ref whose hits all rank below the per-leg pool cutoff is absent,
        and a deep tail undercounts. That matches the headline's
        lexical-lower-bound contract — both describe the retrieved
        universe, not a full corpus scan.

        ``legs_out`` (gr514952) — when a dict is passed, it is cleared and
        populated with each fused candidate's leg provenance:
        ``{chunk_id: {leg: (rank, leg_score)}}``. ``leg`` is ``lex<i>``
        for the i-th non-blank ``q_texts`` leg and ``sem<i>`` for the
        i-th ``query_vecs`` leg; ``rank`` is the chunk's 0-based position
        in that leg and ``leg_score`` the leg's own score (ts_rank for
        lexical, cosine distance for semantic). The map covers the whole
        fused candidate pool — the same universe ``ref_counts_out``
        counts — not only the returned slice, so a caller can apply its
        own corroboration policy (e.g. a semantic-only distance floor,
        which the SQL-side :meth:`search_chunks_fused` fuses internally
        but this application-level fusion previously could not express).
        Empty on the ``literal``/``verbatim`` early-return paths.

        Returns ``(ChunkRow, Ref, fused_score)``, best first.
        """
        # Defensive hard ceiling on the fan-out. The MCP surface and the
        # paper handler both cap queries=/answers= at 8 each, but this
        # method is also a direct target for the agentic tier — an
        # unbounded caller would fire one SQL leg per entry. 32 legs is
        # comfortably above any legitimate broad call (1 + 8 lexical
        # + 1 + 8 + 8 semantic = 26 worst case).
        n_legs = len(q_texts) + len(query_vecs)
        if n_legs > _MULTI_LEG_HARD_CAP:
            raise ValueError(
                f"search_chunks_multi: {n_legs} legs exceeds the hard cap "
                f"{_MULTI_LEG_HARD_CAP} (callers must bound queries=/answers=)"
            )
        if ref_counts_out is not None:
            ref_counts_out.clear()
        if legs_out is not None:
            legs_out.clear()
        m = (mode or "hybrid").strip().lower()
        if m == "literal":
            # Same early-return shape as verbatim: nothing to fuse.
            primary = next((qt for qt in q_texts if qt and qt.strip()), "")
            return self.search_chunks_literal(
                q=primary,
                kind=kind,
                kinds=kinds,
                created_from=created_from,
                created_to=created_to,
                scope_ref_id=scope_ref_id,
                tags=tags,
                exclude_tags=exclude_tags,
                limit=limit,
                offset=offset,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                include_speculative=include_speculative,
                year_from=year_from,
                year_to=year_to,
                chunk_kinds=chunk_kinds,
                chunk_ids=chunk_ids,
                card_kinds=card_kinds,
                has_body=has_body,
            )
        if m == "verbatim":
            # Verbatim keyword match has no relevance gradient to fuse across
            # reformulations — run it once on the primary query and return.
            # ``ref_counts_out`` stays empty on this path (no fused pool).
            primary = next((qt for qt in q_texts if qt and qt.strip()), "")
            return self.search_chunks_keywords(
                terms=primary.split(),
                kind=kind,
                kinds=kinds,
                created_from=created_from,
                created_to=created_to,
                scope_ref_id=scope_ref_id,
                tags=tags,
                exclude_tags=exclude_tags,
                limit=limit,
                offset=offset,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                include_speculative=include_speculative,
                year_from=year_from,
                year_to=year_to,
                chunk_kinds=chunk_kinds,
                chunk_ids=chunk_ids,
                card_kinds=card_kinds,
                has_body=has_body,
            )
        run_lexical = m != "semantic"
        run_semantic = m != "lexical" and bool(query_vecs)
        # A semantic-only request with no usable vectors still answers via
        # the lexical legs (mirrors the single-path embedder-down fallback).
        if not run_semantic and not run_lexical:
            run_lexical = True

        # Over-fetch enough per leg that the fused slice at this depth is
        # populated; deep pagination over a broad search widens the pool.
        pool = max(pool_per_leg, (offset + limit) * 2)
        clean_q = [qt for qt in q_texts if qt and qt.strip()]

        rare_refs: set[int] = set()

        def _fetch_legs() -> list[tuple[str, list[tuple[ChunkRow, Ref, float]]]]:
            legs: list[tuple[str, list[tuple[ChunkRow, Ref, float]]]] = []
            if run_lexical:
                for i, qt in enumerate(clean_q):
                    legs.append(
                        (
                            f"lex{i}",
                            self.search_chunks_lexical(
                                q=qt,
                                kind=kind,
                                kinds=kinds,
                                created_from=created_from,
                                created_to=created_to,
                                scope_ref_id=scope_ref_id,
                                tags=tags,
                                exclude_tags=exclude_tags,
                                limit=pool,
                                exclude_ref_ids=exclude_ref_ids,
                                include_ref_ids=include_ref_ids,
                                include_speculative=include_speculative,
                                year_from=year_from,
                                year_to=year_to,
                                chunk_kinds=chunk_kinds,
                                chunk_ids=chunk_ids,
                                card_kinds=card_kinds,
                                has_body=has_body,
                                rare_refs_out=rare_refs if i == 0 else None,
                            ),
                        )
                    )
            if run_semantic:
                for i, qv in enumerate(query_vecs):
                    legs.append(
                        (
                            f"sem{i}",
                            self.search_chunks_semantic(
                                query_vec=qv,
                                kind=kind,
                                kinds=kinds,
                                created_from=created_from,
                                created_to=created_to,
                                scope_ref_id=scope_ref_id,
                                tags=tags,
                                exclude_tags=exclude_tags,
                                limit=pool,
                                max_distance=max_distance,
                                exclude_ref_ids=exclude_ref_ids,
                                include_ref_ids=include_ref_ids,
                                include_speculative=include_speculative,
                                year_from=year_from,
                                year_to=year_to,
                                chunk_kinds=chunk_kinds,
                                chunk_ids=chunk_ids,
                                card_kinds=card_kinds,
                                has_body=has_body,
                            ),
                        )
                    )
            return legs

        # The per-leg pool caps *chunks* before ``per_paper`` collapses
        # refs, so a pool dominated by one ref's chunks leaves the
        # collapsed window short of ``offset + limit`` — later refs
        # never reach the page, and the caller's one-row probe sees a
        # false "no more". Re-run the legs wider until the window fills,
        # the legs are exhausted, or the widen cap bites (_MULTI_POOL_*).
        pool_cap = pool * _MULTI_POOL_WIDEN_MAX
        while True:
            rare_refs.clear()
            legs = _fetch_legs()

            fused, leg_hits = reciprocal_rank_fusion(
                (
                    (name, ((block.id, score) for block, _ref, score in leg))
                    for name, leg in legs
                ),
                k=k,
            )
            seen: dict[int, tuple[ChunkRow, Ref]] = {}
            for _name, leg in legs:
                for block, ref, _score in leg:
                    seen.setdefault(block.id, (block, ref))

            # Keep primary-query rare papers ahead after fusion and
            # per-paper collapse, including when their abstract card
            # yields to a quotable body chunk.
            if rare_refs:
                bonus = len(legs) / (k + 1)
                for cid, (_block, ref) in seen.items():
                    if ref.id in rare_refs:
                        fused[cid] += bonus

            # Sort by fused score desc; deterministic tiebreak on chunk id.
            ordered = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))

            body_ref_ids = (
                {
                    ref.id
                    for block, ref in seen.values()
                    if not block.chunk_kind.startswith("card_")
                }
                if prefer_body
                else set()
            )
            results: list[tuple[ChunkRow, Ref, float]] = []
            ref_counts: dict[int, int] = {}
            per_paper_count: dict[int, int] = {}
            for cid, score in ordered:
                block, ref = seen[cid]
                if ref.id in body_ref_ids and block.chunk_kind.startswith("card_"):
                    continue
                ref_counts[ref.id] = ref_counts.get(ref.id, 0) + 1
                if per_paper is not None:
                    taken = per_paper_count.get(ref.id, 0)
                    if taken >= per_paper:
                        continue
                    per_paper_count[ref.id] = taken + 1
                results.append((block, ref, score))

            if (
                per_paper is None
                or len(results) >= offset + limit
                or pool >= pool_cap
                or all(len(leg) < pool for _leg_name, leg in legs)
            ):
                break
            pool = min(pool * _MULTI_POOL_WIDEN_FACTOR, pool_cap)

        if legs_out is not None:
            legs_out.update(leg_hits)
        if ref_counts_out is not None:
            ref_counts_out.update(ref_counts)

        return results[offset : offset + limit]

    def search_chunks_across_kinds(
        self,
        *,
        kinds: list[str],
        q: str,
        query_vec: list[float] | None = None,
        q_texts: list[str] | None = None,
        query_vecs: list[list[float]] | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        sort: str = "relevance",
        limit: int = 20,
        offset: int = 0,
        k: int = 60,
        max_distance: float | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        has_body: bool | None = None,
        legs_out: dict[int, dict[str, tuple[int, float]]] | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Cross-kind chunk search — RRF-fused, per-ref best chunk, dated.
        The source-search primitive behind the unified Drive surface:
        searches a *set* of kinds at once (semantic+lexical, RRF-fused
        via :meth:`search_chunks_multi`), collapses to one hit per ref
        (best-scoring chunk), optionally bounds by ``refs.created_at``
        (``since``/``until``), orders by relevance (default),
        ``sort='recency'`` / ``'created'`` (newest created first),
        ``'modified'`` (newest modified first), or ``'oldest'``. ``offset``
        pages. ``exclude_ref_ids`` drops refs from every leg uniformly —
        unlike per-handler cross-kind fan-out
        (``runtime._dispatch_cross_kind``), this runs ONE SQL query over
        every kind, so exclusion never has a per-handler gap.
        ``q_texts``/``query_vecs`` replace the single ``q``/``query_vec``
        for broad (``queries=``/``answers=``) retrieval: each text runs a
        lexical leg, each vector a semantic leg, fused like the paper
        handler's broad path. ``legs_out`` forwards to
        :meth:`search_chunks_multi` — per-hit leg provenance over the
        fused pool (gr514952). Returns ``(ChunkRow, Ref, score)`` one per
        ref; kinds with no embedded chunks just contribute nothing."""
        if not kinds:
            return []
        _sort = (sort or "relevance").strip().lower()
        _q_texts = q_texts if q_texts else [q]
        _query_vecs = (
            query_vecs
            if query_vecs is not None
            else ([query_vec] if query_vec is not None else [])
        )
        by_date = _sort in ("recency", "oldest", "created", "modified")
        if by_date:
            newest_first = _sort != "oldest"
            # A date sort re-ranks a *relevance-qualified* pool by date, so
            # over-fetch beyond the caller's window (the lexical leg still
            # requires an FTS match and the semantic leg a distance floor —
            # the pool is query-relevant by construction, so date-sorting it
            # yields "most recent/oldest among the relevant"). The pool must
            # cover every page up to this ``offset``, so widen by it too.
            pool = max((offset + limit) * 5, 100)
            fused = self.search_chunks_multi(
                q_texts=_q_texts,
                query_vecs=_query_vecs,
                mode=mode,
                kinds=kinds,
                created_from=since,
                created_to=until,
                tags=tags,
                exclude_tags=exclude_tags,
                limit=pool,
                k=k,
                max_distance=max_distance,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                has_body=has_body,
                per_paper=1,  # one best chunk per ref (breadth / triage)
                legs_out=legs_out,
            )
            fused.sort(
                key=lambda t: (
                    (t[1].updated_at if _sort == "modified" else t[1].created_at)
                    or _EPOCH,
                    t[1].id or 0,
                ),
                reverse=newest_first,
            )
            return fused[offset : offset + limit]
        # Relevance: the fused order is final, so delegate offset/limit
        # slicing to search_chunks_multi itself (it widens its own pool
        # by offset+limit internally).
        return self.search_chunks_multi(
            q_texts=_q_texts,
            query_vecs=_query_vecs,
            mode=mode,
            kinds=kinds,
            created_from=since,
            created_to=until,
            tags=tags,
            exclude_tags=exclude_tags,
            limit=limit,
            offset=offset,
            k=k,
            max_distance=max_distance,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            has_body=has_body,
            per_paper=1,
            legs_out=legs_out,
        )

    def search_chunks(
        self,
        *,
        q: str,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        kind: str | None = None,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        k: int = 60,
        max_distance: float | None = None,
        semantic_only_max_distance: float | None = None,
        semantic_only_cut: bool = False,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        include_speculative: bool = False,
        year_from: int | None = None,
        year_to: int | None = None,
        chunk_kinds: list[str] | None = None,
        chunk_ids: list[int] | None = None,
        card_kinds: tuple[str, ...] | None = None,
        has_body: bool | None = None,
        fold_info_out: dict[int, tuple[float | None, bool]] | None = None,
        lexical_info_out: dict[str, bool] | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """Mode-dispatched block search — one entry point over the three
        ranking strategies, so the LLM-facing ``search(mode=…)`` picks a
        mode instead of a function.

        ``lexical_info_out`` reports whether the lexical leg retried with OR;
        modes without a lexical retry report False.

        ``year_from``/``year_to`` are inclusive ``refs.year`` bounds for
        the paper publish-date filter, threaded into all three legs.

        * ``mode='lexical'`` — Postgres FTS only (``search_chunks_lexical``):
          deterministic keyword/exact-phrase/identifier matching, the
          honest tool when the embedder is down.
        * ``mode='semantic'`` — embedding cosine only
          (``search_chunks_semantic``); degrades to lexical without
          ``query_vec``.
        * ``mode='hybrid'``/``None`` (default) — RRF fusion
          (``search_chunks_fused``), itself falling back to lexical
          without ``query_vec``.

        ``semantic_only_max_distance`` only reaches the fused mode — the
        purely lexical modes have no semantic leg to floor, and
        ``mode='semantic'`` already answers to ``max_distance`` alone.
        ``fold_info_out`` (gr514956) likewise reaches only the fused
        mode; the verbatim/literal/lexical modes have no fold metadata
        to report.

        Result tuples are ``(ChunkRow, Ref, score)`` in every mode — score is
        an RRF score, cosine distance, or lexical rank, "more relevant
        first" within a mode, never comparable across modes.
        """
        if lexical_info_out is not None:
            lexical_info_out["or_fallback"] = False
        m = (mode or "hybrid").strip().lower()
        if m == "verbatim":
            return self.search_chunks_keywords(
                terms=q.split(),
                kind=kind,
                scope_ref_id=scope_ref_id,
                tags=tags,
                limit=limit,
                offset=offset,
                exclude_tags=exclude_tags,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                include_speculative=include_speculative,
                year_from=year_from,
                year_to=year_to,
                chunk_kinds=chunk_kinds,
                chunk_ids=chunk_ids,
                card_kinds=card_kinds,
                has_body=has_body,
            )
        if m == "literal":
            return self.search_chunks_literal(
                q=q,
                kind=kind,
                scope_ref_id=scope_ref_id,
                tags=tags,
                limit=limit,
                offset=offset,
                exclude_tags=exclude_tags,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                include_speculative=include_speculative,
                year_from=year_from,
                year_to=year_to,
                chunk_kinds=chunk_kinds,
                chunk_ids=chunk_ids,
                card_kinds=card_kinds,
                has_body=has_body,
            )
        if m == "semantic" and query_vec is not None:
            return self.search_chunks_semantic(
                query_vec=query_vec,
                kind=kind,
                scope_ref_id=scope_ref_id,
                tags=tags,
                limit=limit,
                offset=offset,
                max_distance=max_distance,
                exclude_tags=exclude_tags,
                exclude_ref_ids=(
                    sorted({*(exclude_ref_ids or ()), *semantic_exclude_ref_ids})
                    if semantic_exclude_ref_ids
                    else exclude_ref_ids
                ),
                include_ref_ids=include_ref_ids,
                include_speculative=include_speculative,
                year_from=year_from,
                year_to=year_to,
                chunk_kinds=chunk_kinds,
                chunk_ids=chunk_ids,
                card_kinds=card_kinds,
                has_body=has_body,
            )
        if m == "lexical" or query_vec is None:
            return self.search_chunks_lexical(
                q=q,
                kind=kind,
                scope_ref_id=scope_ref_id,
                tags=tags,
                limit=limit,
                offset=offset,
                exclude_tags=exclude_tags,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                include_speculative=include_speculative,
                year_from=year_from,
                year_to=year_to,
                chunk_kinds=chunk_kinds,
                chunk_ids=chunk_ids,
                card_kinds=card_kinds,
                has_body=has_body,
                lexical_info_out=lexical_info_out,
            )
        return self.search_chunks_fused(
            q=q,
            query_vec=query_vec,
            kind=kind,
            scope_ref_id=scope_ref_id,
            tags=tags,
            exclude_tags=exclude_tags,
            limit=limit,
            offset=offset,
            k=k,
            max_distance=max_distance,
            semantic_only_max_distance=semantic_only_max_distance,
            semantic_only_cut=semantic_only_cut,
            exclude_ref_ids=exclude_ref_ids,
            semantic_exclude_ref_ids=semantic_exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            include_speculative=include_speculative,
            year_from=year_from,
            year_to=year_to,
            chunk_kinds=chunk_kinds,
            chunk_ids=chunk_ids,
            card_kinds=card_kinds,
            has_body=has_body,
            lexical_info_out=lexical_info_out,
            fold_info_out=fold_info_out,
        )

    # -- relative navigation ------------------------------------

    #: Kinds whose chunks form a tree (``parent_chunk_id`` + ``pos``) rather
    #: than a flat ``ord`` sequence. ``draft`` and ``plan`` — both ride the
    #: draft chunk-tree substrate, so their relative navigation walks the
    #: hierarchy and is handled by the draft mixin / PlanHandler itself.
    _TREE_CHUNK_KINDS: frozenset[str] = frozenset({"draft", "plan"})

    def resolve_relative(self, handle: str) -> tuple[str, str] | None:
        """Resolve a relative chunk handle to ``(kind, per-kind selector)``.

        Examples (flat ``ord``-based kinds — paper, plaintext, …):
        ``pc<id>+1``→next chunk→``(kind,'slug~<ord+1>')``;
        ``pc<id>-2``→two back→``(kind,'slug~<ord-2>')``;
        ``pc<id>-2..3``→signed span→``(kind,'slug~<lo>..<hi>')``;
        ``pc<id>^``→no hierarchy (flat)→``None``.

        ``None`` when ``handle`` has no valid operator, the base chunk is
        missing, the operator is unsupported for the kind, or the target
        falls outside the document. Tree-structured kinds (``draft``)
        resolve via the draft mixin — this returns ``None`` for them so
        the caller routes there."""
        parsed = handle_registry.parse_relative(handle)
        if parsed is None:
            return None
        kind, _is_chunk, chunk_id, op = parsed
        if kind in self._TREE_CHUNK_KINDS:
            return None  # draft tree walk lives in the draft mixin
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT c.ref_id, c.ord, r.kind, "
                "(SELECT id_value FROM ref_identifiers ri "
                " WHERE ri.ref_id = r.ref_id AND ri.id_kind = 'cite_key' "
                " ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug "
                "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
                "WHERE c.chunk_id = %s AND r.retired_at IS NULL AND c.ord >= 0",
                (chunk_id,),
            ).fetchone()
            if row is None:
                return None
            ref_id, ord_, row_kind, slug = int(row[0]), int(row[1]), str(row[2]), row[3]
            if row_kind != kind or slug is None:
                return None  # kind/prefix mismatch, or no addressable slug
            kind_tag, *rest = op
            if kind_tag == "ancestor":
                return None  # flat kinds have no enclosing structure to climb
            max_row = conn.execute(
                "SELECT max(ord) FROM chunks WHERE ref_id = %s AND ord >= 0",
                (ref_id,),
            ).fetchone()
            max_ord = int(max_row[0]) if max_row and max_row[0] is not None else ord_

            if kind_tag == "step":
                (n,) = rest
                target = ord_ + n
                if target < 0 or target > max_ord:
                    return None
                # The neighbour must actually exist (ord can be sparse after
                # card-chunk gaps, though body chunks are dense in practice).
                exists = conn.execute(
                    "SELECT 1 FROM chunks WHERE ref_id = %s AND ord = %s",
                    (ref_id, target),
                ).fetchone()
                if exists is None:
                    return None
                return kind, f"{slug}~{target}"

            # span: signed offsets around the anchor, clamped to the document.
            lo_off, hi_off = rest
            lo = max(0, ord_ + lo_off)
            hi = min(max_ord, ord_ + hi_off)
            if lo > hi:
                return None
            return kind, f"{slug}~{lo}..{hi}"

    # -- CRUD (Phase 2 — v2 chunks table) ----------------------------------

    def insert_chunks(
        self,
        ref_id: int,
        blocks: list[ChunkInsert],
        *,
        replace: bool = False,
        conn: Connection | None = None,
    ) -> list[ChunkRow]:
        """Bulk-insert chunks (body, ord>=0) for a ref. ``replace=True``
        deletes existing chunks for ``ref_id`` first (re-ingest path).
        Caller owns ``pos`` numbering — no reordering.

        Mapping per block: ``pos``→``chunks.ord``, ``text``→``chunks.text``,
        ``slug``→``chunks.meta['slug']``, ``meta``→``chunks.meta`` (merged
        with slug), ``embedding`` (if set)→``chunk_embeddings`` row,
        ``density`` (if set)→``tags``+``chunk_tags`` row, ``chunk_kind``
        defaults ``'paragraph'`` (override via ``meta['chunk_kind']``).
        """
        if not blocks:
            return []

        def _do(c: Connection) -> list[ChunkRow]:
            if replace:
                # v2 cascade: chunks → chunk_embeddings/chunk_summaries/
                # chunk_tags via ON DELETE CASCADE.
                c.execute("DELETE FROM chunks WHERE ref_id = %s", (ref_id,))

            embedder_name: str | None = None
            density_tag_ids: dict[str, int] = {}
            out: list[ChunkRow] = []
            for b in blocks:
                # Build the chunks.meta payload: caller's meta merged
                # with the prose slug under 'slug' so it round-trips.
                meta = dict(b.meta or {})
                if b.slug is not None:
                    meta["slug"] = b.slug
                chunk_kind = meta.pop("chunk_kind", _DEFAULT_CHUNK_KIND)
                section_path = list(meta.pop("section_path", ()) or ())
                row = c.execute(
                    "INSERT INTO chunks "
                    "(ref_id, ord, chunk_kind, text, token_count, "
                    " section_path, meta) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                    f"RETURNING {_CHUNKS_COLS}",
                    (
                        ref_id,
                        b.ord,
                        chunk_kind,
                        b.text,
                        b.token_count,
                        section_path,
                        Jsonb(meta),
                    ),
                ).fetchone()
                assert row is not None
                block = _row_to_chunk(row)

                # Embedding side-table write. v2 splits embeddings out
                # so a chunk can carry multiple vectors (one per
                # registered embedder); we write only the default one
                # from this mixin's API.
                if b.embedding is not None:
                    if embedder_name is None:
                        embedder_name = self._default_embedder_name(c)
                    c.execute(
                        "INSERT INTO chunk_embeddings "
                        "(chunk_id, embedder, vector, status, attempts) "
                        "VALUES (%s, %s, %s, 'ok', 1) "
                        "ON CONFLICT (chunk_id, embedder) DO UPDATE "
                        "SET vector = EXCLUDED.vector, status = 'ok', "
                        "    attempts = chunk_embeddings.attempts + 1",
                        (block.id, embedder_name, b.embedding),
                    )

                # Density side-table write. v2 stores density as a
                # tag in namespace='DENSITY'; the partial unique
                # constraint on tags(namespace, value) gives us a
                # natural upsert. Chunk-level via chunk_tags.
                if b.density is not None:
                    tag_id = density_tag_ids.get(b.density)
                    if tag_id is None:
                        tag_id = _upsert_tag(c, "DENSITY", b.density)
                        density_tag_ids[b.density] = tag_id
                    c.execute(
                        "INSERT INTO chunk_tags (chunk_id, tag_id, set_by) "
                        "VALUES (%s, %s, 'system') "
                        "ON CONFLICT (chunk_id, tag_id) DO NOTHING",
                        (block.id, tag_id),
                    )

                # Re-read so the returned ChunkRow carries the post-write
                # density/embedding state (the initial _row_to_chunk
                # row had them NULL on the SELECT projection).
                out.append(
                    _refetch_chunk(c, block.id) if (b.embedding or b.density) else block
                )
            return out

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def replace_body_chunk(
        self,
        ref_id: int,
        new_text: str,
        *,
        chunk_kind: str,
        source: str = "agent",
        reason: str | None = None,
        op: str | None = None,
        conn: Connection | None = None,
        repointed_out: list[ChunkLinkRehome] | None = None,
    ) -> str | None:
        """Replace the single body chunk of ``chunk_kind`` for a ref.

        ``reason`` (the edit verb's ``reason=``) lands first in the event
        payload, so the ``view='log'`` one-liner shows it. ``op`` names
        the edit's op kind when it isn't a plain rewrite — today
        ``'delete-span'`` (``edit(mode='delete')``, gr503460) — so the
        audit row distinguishes a span deletion from a replace.
        Delete + re-insert, never an in-place UPDATE: a non-draft chunk's
        ``content_sha`` is NULL, so an UPDATE would leave old
        ``chunk_embeddings``/``chunk_summaries`` stale (the embed worker
        keys on ``content_sha IS DISTINCT FROM``, unmoved by a text-only
        UPDATE) — delete cascades the derived rows, the fresh insert
        re-enters the embed+keyword queues. New chunk lands at the old
        ord (or the next free ord if none existed).

        Link endpoints pinned on the doomed chunk(s) are re-homed onto
        the replacement before the DELETE — ``links.src/dst_chunk_id``
        are ``ON DELETE CASCADE``, so without the re-point an inbound
        ``derived-from`` (or any chunk-scoped edge) silently died with
        the old body (gr782951). ``repointed_out`` receives the
        :class:`ChunkLinkRehome` report so the caller can name the moves
        — and the collisions that dropped an edge — in the ack.

        Writers serialize on the parent ``refs`` row (``FOR NO KEY
        UPDATE``) before the doomed chunks are read — without it a
        second rewrite resumes its chunk lock to zero rows and appends
        a second body (review td784428). The replacement then goes in
        at a scratch ord and settles at the old one after the DELETE;
        the settle runs under ``precis.trust_internal`` (migration
        0369) so the rewrite's audit stays at the single body
        ``revise`` act a plain DELETE + INSERT records.

        Writes a ``body_replaced`` ``ref_events`` row (old+new text) for
        ``view='log'``. Returns the previous text, or ``None`` if absent.
        Mirrors :meth:`replace_ref_text` for a chunk-backed body
        (memory/todo) rather than ``refs.title``.
        """

        def _do(c: Connection) -> str | None:
            # Serialize body writers on the parent ref BEFORE reading
            # the chunks: a second rewrite that only waited on the
            # doomed rows' locks resumes to zero rows under READ
            # COMMITTED (the first writer deleted them) and would take
            # the no-body path, appending a second body chunk after the
            # first replacement (review td784428). The refs row is the
            # lock every caller already takes — ``_write_body`` holds
            # NO KEY UPDATE, this function's own ``updated_at`` write
            # takes the same level — so taking it first keeps the
            # whole store's lock order ref → chunk. NO KEY UPDATE (not
            # FOR UPDATE): it still conflicts with a second writer's
            # NO KEY UPDATE, but does not block the FOR KEY SHARE an
            # FK check on a *different* ref's row takes — a reciprocal
            # mention edit would otherwise deadlock (each writer holds
            # its own ref, then checks the other's).
            c.execute(
                "SELECT 1 FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (ref_id,),
            )
            # FOR UPDATE (not the lighter NO KEY): a link insert pinned
            # on a doomed chunk takes FOR KEY SHARE on it for the FK
            # check — it must wait out this transaction and fail the
            # check once the chunk is gone, never commit an edge the
            # DELETE then silently cascades away (gr782951).
            rows = c.execute(
                "SELECT chunk_id, text, ord FROM chunks "
                "WHERE ref_id = %s AND chunk_kind = %s "
                "ORDER BY ord ASC FOR UPDATE",
                (ref_id, chunk_kind),
            ).fetchall()
            old_text = rows[0][1] if rows else None
            doomed = [int(r[0]) for r in rows]
            if rows:
                pos = int(rows[0][2])
            else:
                # No body yet: ord 0 when free (readers such as taproot's
                # ord=0 finding_body join expect it there), else the next
                # free ord — a tag_overflow or comment chunk may already
                # hold 0 (UNIQUE (ref_id, ord)).
                nxt = c.execute(
                    "SELECT CASE WHEN EXISTS (SELECT 1 FROM chunks "
                    "WHERE ref_id = %s AND ord = 0) "
                    "THEN (SELECT MAX(ord) + 1 FROM chunks "
                    "WHERE ref_id = %s AND ord >= 0) ELSE 0 END",
                    (ref_id, ref_id),
                ).fetchone()
                pos = int(nxt[0]) if nxt is not None else 0
            insert_ord = pos
            if doomed:
                # The replacement goes in at a scratch ord — UNIQUE
                # (ref_id, ord) keeps ``pos`` occupied until the doomed
                # rows are gone — so the edges can be re-homed onto it
                # before the DELETE cascades them away.
                nxt_ord = c.execute(
                    "SELECT MAX(ord) + 1 FROM chunks WHERE ref_id = %s",
                    (ref_id,),
                ).fetchone()
                insert_ord = int(nxt_ord[0]) if nxt_ord is not None else 0
            blocks = self.insert_chunks(
                ref_id,
                [
                    ChunkInsert(
                        ord=insert_ord,
                        text=new_text,
                        meta={"chunk_kind": chunk_kind},
                    )
                ],
                conn=c,
            )
            if doomed:
                rehome = _rehome_chunk_links(c, doomed, blocks[0].id)
                if repointed_out is not None:
                    repointed_out[:] = [rehome]
                c.execute(
                    "DELETE FROM chunks WHERE chunk_id = ANY(%s::bigint[])",
                    (doomed,),
                )
                # The ord settle is bookkeeping, not a body change: run
                # it through the internal door (0369 —
                # ``precis_trust_chunks_upd`` honors
                # ``precis.trust_internal``) so the rewrite's audit
                # stays at the single body ``revise`` act the
                # DELETE + INSERT already records — no second guard
                # pass for a move that changes no content (review
                # td784428).
                c.execute("SELECT set_config('precis.trust_internal', 'on', true)")
                c.execute(
                    "UPDATE chunks SET ord = %s WHERE chunk_id = %s",
                    (pos, blocks[0].id),
                )
                c.execute("SELECT set_config('precis.trust_internal', '', true)")
            c.execute(
                "UPDATE refs SET updated_at = now() WHERE ref_id = %s",
                (ref_id,),
            )
            c.execute(
                "INSERT INTO ref_events (ref_id, source, event, payload) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (
                    ref_id,
                    source,
                    "body_replaced",
                    Jsonb(
                        {
                            **({"op": op} if op else {}),
                            **({"reason": reason} if reason else {}),
                            "old_text": old_text,
                            "new_text": new_text,
                        }
                    ),
                ),
            )
            return old_text

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def delete_body_chunk(
        self,
        ref_id: int,
        *,
        chunk_kind: str,
        source: str = "agent",
        reason: str | None = None,
        op: str | None = None,
        conn: Connection | None = None,
        repointed_out: list[ChunkLinkRehome] | None = None,
    ) -> str | None:
        """Delete the single body chunk of ``chunk_kind`` for a ref.

        The clear door ``edit(mode='replace', body='')`` uses — dropping
        the row outright rather than storing an empty chunk (gr515178).
        Same append-only discipline as :meth:`replace_body_chunk`: DELETE
        cascades the derived embedding/summary rows, and a
        ``body_replaced`` ``ref_events`` row (old text, ``new_text``
        NULL, ``op`` naming the clear) keeps ``view='log'`` honest.
        Edges pinned on the doomed chunk are de-grounded to ref-level
        first — the same ``ON DELETE CASCADE`` hole :meth:`replace_body_chunk`
        re-points around (gr782951); with no replacement chunk the edge
        survives scoped to the ref. ``repointed_out`` receives the
        :class:`ChunkLinkRehome` report — a de-grounded edge that lands
        on an identical ref-level one is dropped, and the report names
        it so the caller's ack can say so. Returns the previous text.
        When no such chunk exists nothing is written — no ``updated_at``
        bump, no audit row — and ``None`` comes back so the caller can
        say "no body to clear". Writers serialize on the parent ``refs``
        row first, as :meth:`replace_body_chunk` does — a clear that
        only waited on a doomed row's lock would resume to zero rows
        after a racing rewrite and report "no body" over a fresh one
        (review td784428).
        """

        def _do(c: Connection) -> str | None:
            # The same parent-ref serialization :meth:`replace_body_chunk`
            # takes: a clear that only waited on a doomed row's lock would
            # resume to zero rows after a racing rewrite deleted it and
            # report "no body" while a fresh body now sits committed.
            c.execute(
                "SELECT 1 FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (ref_id,),
            )
            # FOR UPDATE for the same reason :meth:`replace_body_chunk`
            # locks its doomed rows: a racing chunk-pinned link insert
            # must fail the FK check, never commit a doomed edge.
            rows = c.execute(
                "SELECT chunk_id, text FROM chunks "
                "WHERE ref_id = %s AND chunk_kind = %s "
                "ORDER BY ord ASC FOR UPDATE",
                (ref_id, chunk_kind),
            ).fetchall()
            if not rows:
                return None
            old_text = rows[0][1]
            doomed = [int(r[0]) for r in rows]
            rehome = _rehome_chunk_links(c, doomed, None)
            if repointed_out is not None:
                repointed_out[:] = [rehome]
            c.execute(
                "DELETE FROM chunks WHERE chunk_id = ANY(%s::bigint[])",
                (doomed,),
            )
            c.execute(
                "UPDATE refs SET updated_at = now() WHERE ref_id = %s",
                (ref_id,),
            )
            c.execute(
                "INSERT INTO ref_events (ref_id, source, event, payload) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (
                    ref_id,
                    source,
                    "body_replaced",
                    Jsonb(
                        {
                            **({"op": op} if op else {}),
                            **({"reason": reason} if reason else {}),
                            "old_text": old_text,
                            "new_text": None,
                        }
                    ),
                ),
            )
            return old_text

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def chunk_link_rehome_preview(
        self,
        ref_id: int,
        *,
        chunk_kind: str,
        clear: bool = False,
        conn: Connection | None = None,
    ) -> ChunkLinkRehome | None:
        """Read-only mirror of :meth:`replace_body_chunk`'s edge re-home
        (gr782951) — the dry-run disclosure. ``clear=True`` previews
        :meth:`delete_body_chunk` instead: endpoints de-ground to
        ref-level (``NULL``) rather than onto a replacement chunk, so a
        drop is a collision with an existing ref-level edge.

        The move plan runs against the live ``chunk_kind`` chunks with a
        never-real placeholder id as the replacement (or ``NULL`` on a
        clear), through the same collision predicate the write enforces:
        a re-point or drop the preview names is what the write will do.
        Returns ``None`` when no edge is pinned on the body chunk (the
        common case — callers stay silent).
        """

        def _do(c: Connection) -> ChunkLinkRehome | None:
            doomed = [
                int(r[0])
                for r in c.execute(
                    "SELECT chunk_id FROM chunks WHERE ref_id = %s AND chunk_kind = %s",
                    (ref_id, chunk_kind),
                ).fetchall()
            ]
            if not doomed:
                return None
            moved, dropped = _chunk_link_move_plan(
                c, doomed, None if clear else _PREVIEW_CHUNK_ID
            )
            if not moved and not dropped:
                return None
            evidence_lost = 0
            if dropped:
                row = c.execute(
                    "SELECT count(*) FROM evidence_anchors "
                    "WHERE link_id = ANY(%s::bigint[])",
                    (dropped,),
                ).fetchone()
                evidence_lost = int(row[0]) if row else 0
            return ChunkLinkRehome(
                moved=moved, dropped=tuple(dropped), evidence_lost=evidence_lost
            )

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def set_ref_title(
        self,
        ref_id: int,
        new_title: str,
        *,
        source: str = "agent",
        conn: Connection | None = None,
    ) -> str | None:
        """Update a ref's ``title`` header (the short title, not the body).

        For chunk-backed bodies (memory / todo, migration 0050) the prose
        lives in a chunk and ``refs.title`` is just the header, so a title
        edit is a lightweight UPDATE + a ``title_changed`` audit row.
        Returns the old title, or ``None`` if the ref is missing/deleted.
        """

        def _do(c: Connection) -> str | None:
            row = c.execute(
                "SELECT title FROM refs WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            if row is None:
                return None
            old_title = row[0]
            c.execute(
                "UPDATE refs SET title = %s, updated_at = now() WHERE ref_id = %s",
                (new_title, ref_id),
            )
            c.execute(
                "INSERT INTO ref_events (ref_id, source, event, payload) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (
                    ref_id,
                    source,
                    "title_changed",
                    Jsonb({"old_title": old_title, "new_title": new_title}),
                ),
            )
            return old_title

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def upsert_card_combined(
        self,
        ref_id: int,
        text: str,
        *,
        conn: Connection | None = None,
    ) -> int:
        """(Re-)emit a ref's ``card_combined`` chunk (``ord = -1``).

        DELETE+INSERT — never in-place UPDATE — so the embedding /
        summary cascade re-runs cleanly: deleting the old ``ord=-1``
        row cascades away its ``chunk_embeddings`` / ``chunk_summaries``
        rows, and the fresh INSERT re-enters the embed worker's queue.
        Idempotent: safe on create (no existing card) and on edit
        (replaces it).

        This makes note-like kinds embeddable (today: ``memory``) so
        ``search_chunks_semantic`` finds true cosine neighbours rather
        than only lexical ``refs.title`` matches. Returns the new
        ``chunk_id``.
        """

        def _do(c: Connection) -> int:
            # Explicit for auditability. When a caller passes its own
            # ``conn`` (already inside a transaction) this nests as a
            # savepoint; on the self-managed pool connection it's the
            # real transaction — either way the DELETE+INSERT is atomic.
            with c.transaction():
                c.execute(
                    "DELETE FROM chunks WHERE ref_id = %s AND ord = -1",
                    (ref_id,),
                )
                row = c.execute(
                    "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
                    "VALUES (%s, -1, 'card_combined', %s, '{}'::jsonb) "
                    "RETURNING chunk_id",
                    (ref_id, text),
                ).fetchone()
            assert row is not None
            return int(row[0])

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def sync_header_card(
        self,
        ref_id: int,
        *,
        conn: Connection | None = None,
    ) -> int | None:
        """Re-emit a memory's header card from ``refs.title`` + ``meta.hook``.

        The card (``card_combined``, ``ord=-1``) holds ``title\nhook`` —
        never the body — so title and hook are searchable by both legs
        without double-embedding the ``memory_body`` prose. Empty parts are
        skipped; with both empty any existing card is deleted instead of
        writing an empty one. Returns the new ``chunk_id`` or ``None``.
        Call inside the transaction that changed the title / hook.
        """

        def _do(c: Connection) -> int | None:
            row = c.execute(
                "SELECT title, meta->>'hook' FROM refs WHERE ref_id = %s",
                (ref_id,),
            ).fetchone()
            if row is None:
                return None
            text = header_card_text(row[0], row[1])
            if not text:
                c.execute(
                    "DELETE FROM chunks WHERE ref_id = %s AND ord = -1",
                    (ref_id,),
                )
                return None
            return self.upsert_card_combined(ref_id, text, conn=c)

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    # ── salience (dreaming target selection) ───────────────────────

    def bump_salience(self, chunk_ids: list[int]) -> int:
        """Record an external access for a result page (set-based). One
        in-DB ``bump_salience(ids)`` call advances ``last_seen=now()`` +
        ``accesses += 1`` for the whole page in one round-trip
        (gr690614, §Access accounting). Metadata-only —
        never touches ``chunks.text`` — the one write permitted on the
        search path. SECURITY DEFINER since migration 0137, so it also
        works from a read-only connection (``write:none`` resolves to
        ``agent_ro``; without this every read verb's access accounting
        would hard-fail under it).

        No-op when ``chunk_ids`` is empty, or inside
        :func:`as_dream_actor` (the dreamer's own reads must not heat the
        region it's wandering into an echo chamber). Returns the count
        bumped (0 when suppressed)."""
        if not chunk_ids or background_actor_active():
            return 0
        with self.pool.connection() as conn:
            conn.execute("SELECT bump_salience(%s)", (list(chunk_ids),))
        return len(chunk_ids)

    def bump_salience_for_ref(self, ref_id: int) -> int:
        """Heat every body chunk of a ref — "a human is reading this document".

        Ref-scoped :meth:`bump_salience`: advances ``last_seen=now()`` +
        ``accesses`` on all of ``ref_id``'s body chunks (``ord >= 0``) in one
        round-trip. The paper reader calls this on open so the just-viewed
        document rises for both the ``llm_summarize`` hot tier (summarise it
        first) and the dreamer (``argmax(last_seen - last_dreamt)``) — the
        same heat signal, one bump.

        No-op inside a background actor (the echo-chamber guard
        :func:`background_actor_active`, shared with :meth:`bump_salience`) and
        when the ref has no body chunks. Returns the number bumped.
        """
        if background_actor_active():
            return 0
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord >= 0",
                (ref_id,),
            ).fetchall()
            ids = [int(r[0]) for r in rows]
            if ids:
                conn.execute("SELECT bump_salience(%s)", (ids,))
        return len(ids)

    def touch_attended(
        self,
        actor: str,
        chunk_ids: list[int],
        *,
        conn: Connection | None = None,
    ) -> int:
        """Stamp ``last_<actor> = now()`` on chunks an attention loop touched.

        Run-end rotation step shared by every attention actor (dream,
        watch, …): everything the loop surfaced is stamped so its
        ``last_seen - last_<actor>`` score drops and a *different* region
        tops the next run (gr690614, §Selection;
        the watcher). The act of looking *is* the anti-repeat
        mechanism. ``actor`` selects the rotation column via
        :data:`_ATTENTION_COLUMNS` (unknown actor → KeyError).
        Metadata-only, same as :meth:`bump_salience`. Returns the count
        stamped.
        """
        if not chunk_ids:
            return 0
        col = _ATTENTION_COLUMNS[actor]
        # ``col`` is a whitelisted identifier, never caller input.
        sql = f"UPDATE chunks SET {col} = now() WHERE chunk_id = ANY(%s)"
        ids = list(chunk_ids)
        if conn is not None:
            conn.execute(sql, (ids,))
        else:
            with self.pool.connection() as c:
                c.execute(sql, (ids,))
        return len(ids)

    def touch_last_dreamt(
        self,
        chunk_ids: list[int],
        *,
        conn: Connection | None = None,
    ) -> int:
        """Dreamer rotation stamp — :meth:`touch_attended` with ``"dream"``."""
        return self.touch_attended("dream", chunk_ids, conn=conn)

    def card_chunk_ids(self, ref_ids: list[int]) -> list[int]:
        """Resolve the primary salience-bearing chunk id per ref.

        Ref-level search (memory) returns refs, not chunks, but salience
        lives on chunks. This maps a page of hit ref ids to the chunk ids
        :meth:`bump_salience` should heat, one per ref: the ``card_combined``
        card (``ord=-1``) when the ref has one, else the lowest-ord body
        chunk (e.g. a memory's ``memory_body`` at ``ord=0`` — memory bodies
        moved off ``refs.title`` into a chunk in migration 0050, so there is
        no card any more). Refs with no chunk at all contribute nothing, so
        calling this for a mixed/numeric-kind page is safe.
        """
        if not ref_ids:
            return []
        with self.pool.connection() as conn:
            rows = conn.execute(
                # Prefer the card (ord=-1), else the lowest-ord body chunk.
                "SELECT DISTINCT ON (ref_id) chunk_id FROM chunks "
                "WHERE ref_id = ANY(%s) "
                "ORDER BY ref_id, (ord = -1) DESC, ord ASC",
                (list(ref_ids),),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def chunk_word_counts(
        self, ref_ids: list[int], *, chunk_kind: str
    ) -> dict[int, int]:
        """Word count of each ref's ``chunk_kind`` body chunk(s), batched.

        Feeds the memory list view's "how much body is hiding behind the id"
        column now that ``refs.title`` is a short title, not the prose. One
        query for the whole page (no N+1); refs with no such chunk are absent
        from the map (caller defaults to 0). POSIX whitespace avoids SQL
        escape strings consuming regex backslashes; discard empty tokens
        so leading/trailing whitespace and whitespace-only chunks add zero.
        """
        if not ref_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id, "
                "SUM(cardinality(array_remove("
                "  regexp_split_to_array(text, '[[:space:]]+'), ''"
                ")))::int "
                "FROM chunks "
                "WHERE chunk_kind = %s AND ref_id = ANY(%s) AND btrim(text) <> '' "
                "GROUP BY ref_id",
                (chunk_kind, list(ref_ids)),
            ).fetchall()
        return {int(r[0]): int(r[1]) for r in rows}

    def stored_body_byte_counts(self, ref_ids: Any) -> dict[int, int]:
        """``{ref_id: stored body bytes}`` read straight off
        ``ref_body_bytes`` (migration 0266's side table) — one grouped
        query, refs with no row yet simply absent. The ring/hub-row
        read: a missing row means "not yet computed" and renders no
        size — never a per-row aggregate fallback (a ring isn't
        page-bounded)."""
        ids = [int(r) for r in ref_ids]
        if not ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id, body_bytes FROM ref_body_bytes WHERE ref_id = ANY(%s)",
                (ids,),
            ).fetchall()
        return {int(r): int(n) for r, n in rows}

    def body_byte_counts(self, ref_ids: Any) -> dict[int, int]:
        """``{ref_id: stored body bytes}`` for a page of refs.

        The size column every fetchable-row listing shows
        (:func:`precis._result_budget.size_cell`): the ref's live body
        chunks (``ord >= 0``) summed as ``octet_length`` — the same
        byte unit the result-budget caps count in, now stored in the
        ``ref_body_bytes`` side table (migration 0266; the worker pass
        keeps it current) so a page costs one PK-lookup read, not an
        aggregate scan of the chunk text. Refs with no row yet fall
        back to the old aggregate over their ids only — page-bounded,
        and shrinking to zero as the recompute fills. A row-less ref
        with no chunks maps to 0.
        """
        ids = [int(r) for r in ref_ids]
        if not ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT r.ref_id, b.body_bytes FROM refs r "
                "LEFT JOIN ref_body_bytes b ON b.ref_id = r.ref_id "
                "WHERE r.ref_id = ANY(%s)",
                (ids,),
            ).fetchall()
            out: dict[int, int] = {}
            pending: list[int] = []
            for rid, n in rows:
                if n is None:
                    pending.append(int(rid))
                else:
                    out[int(rid)] = int(n)
            if pending:
                filled = conn.execute(
                    "SELECT ref_id, COALESCE(SUM(octet_length(text)), 0)::bigint "
                    "FROM chunks "
                    "WHERE ref_id = ANY(%s) AND ord >= 0 AND retired_at IS NULL "
                    "GROUP BY ref_id",
                    (pending,),
                ).fetchall()
                for rid, n in filled:
                    out[int(rid)] = int(n)
                for rid in pending:
                    out.setdefault(rid, 0)
        return out

    def select_salient(
        self,
        actor: str,
        *,
        kinds: tuple[str, ...] = ("paper", "memory"),
        limit: int = 1,
        boost_kind: str | None = None,
        boost_seconds: float = 0.0,
        embedded_only: bool = False,
    ) -> list[int]:
        """Most-due salient chunks for ``actor``:
        ``argmax(last_seen - last_<actor>)``. The shared
        attention-selection primitive (gr690614, §Target
        selection; the watcher mirrors it) — knob-free, no decay, no
        sampling. ``actor`` selects the rotation column via
        :data:`_ATTENTION_COLUMNS` (unknown actor → KeyError), restricted
        to live refs of ``kinds``. Ties break on ``chunk_id`` for
        deterministic selection. Returns up to ``limit`` ids, most-due
        first (empty if none).

        ``boost_kind``+``boost_seconds``: a chunk of ``boost_kind`` sorts
        as if ``boost_seconds`` more overdue — **over-weights drafts** in
        the dream rotation (what the operator is looking at) without
        starving the rest (a long-overdue paper can still out-score a
        freshly-dreamt draft). No boost preserves pure ``argmax``.

        ``embedded_only`` restricts to chunks with an ``ok`` embedding.
        Needed for the dream seed: :meth:`dreamable_region` bails empty
        when the most-due seed has no vector, so on a partially-embedded
        corpus (patents mid-backfill, gr48249) pure argmax could land on
        an un-embedded seed and dream nothing despite embedded siblings.
        Off by default so attention/watch keep pure due-ness.
        """
        col = _ATTENTION_COLUMNS[actor]
        with self.pool.connection() as conn:
            embed_join = ""
            params: list[Any] = []
            if embedded_only:
                embed_join = (
                    "JOIN chunk_embeddings ce "
                    "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
                    "  AND ce.status = 'ok' AND ce.vector IS NOT NULL "
                )
                params.append(self._default_embedder_name(conn))
            params += [list(kinds), boost_kind or "", float(boost_seconds), limit]
            rows = conn.execute(
                # ``col`` is a whitelisted identifier, never caller input.
                # The boost adds an interval to the due-ness score for
                # rows of ``boost_kind`` (empty string matches nothing →
                # no boost), keeping the ORDER BY param-stable.
                f"""
                SELECT c.chunk_id
                FROM chunks c
                JOIN refs r ON r.ref_id = c.ref_id
                {embed_join}
                WHERE r.retired_at IS NULL
                  AND c.retired_at IS NULL
                  AND r.kind = ANY(%s)
                ORDER BY (
                    (c.last_seen - c.{col})
                    + CASE WHEN r.kind = %s
                           THEN make_interval(secs => %s)
                           ELSE interval '0' END
                ) DESC, c.chunk_id
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [int(r[0]) for r in rows]

    def select_dream_seed(
        self,
        *,
        kinds: tuple[str, ...] = ("paper", "memory"),
    ) -> int | None:
        """Dream seed — single most-due chunk via :meth:`select_salient`.

        Over-weights ``draft`` chunks (when drafts are in scope) by
        ``_draft_dream_boost_seconds()`` so the dreamer favours the
        documents the operator is actively writing — a "kinda" tilt, not
        a takeover (the boost is a few days of due-ness, so a much-more-
        overdue paper still wins). Tune via ``PRECIS_DREAM_DRAFT_BOOST_DAYS``
        (0 disables). Preserves the original signature for existing tests.
        """
        boost = _draft_dream_boost_seconds() if "draft" in kinds else 0.0
        ids = self.select_salient(
            "dream",
            kinds=kinds,
            limit=1,
            boost_kind="draft",
            boost_seconds=boost,
            # The seed must be embeddable, else dreamable_region returns an
            # empty region and dreaming silently no-ops on a partially-
            # embedded corpus (gr48249: patents mid-backfill kept seeding an
            # un-embedded chunk and losing the whole patent dream anchor).
            embedded_only=True,
        )
        return ids[0] if ids else None

    def dreamable_region(
        self,
        *,
        kinds: tuple[str, ...] = ("paper", "memory"),
        n: int = 12,
    ) -> tuple[int | None, list[tuple[ChunkRow, Ref, float]]]:
        """The focus region: the salience seed + its ANN neighbourhood.
        Backs ``search(view='dreamable')`` (gr690614,
        §view='dreamable'). Picks the most-due seed via
        :meth:`select_dream_seed`, returns the ``n`` nearest embedded
        chunks (seed included) over ``kinds`` — a single cosine
        neighbourhood, **not** a sub-clustered carve-up (no HDBSCAN/GMM;
        the plain ring *is* the region). Card chunks (``ord=-1``)
        included so a memory's only embedded chunk is reachable.

        Returns ``(seed_chunk_id, [(block, ref, cosine)])`` nearest-first;
        ``(None, [])`` when no embedded target chunk exists. The seed is
        chosen ``embedded_only`` (gr48249), so it always carries a vector
        when non-``None``.

        Pure retrieval — stamping ``last_dreamt`` on surfaced chunks is
        the caller's job (dream dispatch), keeping this store-level read
        side-effect-free."""
        seed_id = self.select_dream_seed(kinds=kinds)
        if seed_id is None:
            return None, []
        seed_vec = self.get_chunk_vector(seed_id)
        if seed_vec is None:
            return seed_id, []
        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        sql = (
            f"SELECT {proj}, {_REFS_COLS_ALIASED}, "
            "       (ce.vector <=> %s::vector) AS dist "
            "FROM chunks c "
            "JOIN refs r ON r.ref_id = c.ref_id "
            "JOIN chunk_embeddings ce "
            "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
            "WHERE r.retired_at IS NULL "
            "  AND c.retired_at IS NULL "
            "  AND ce.vector IS NOT NULL AND ce.status = 'ok' "
            "  AND r.kind = ANY(%s) "
            "ORDER BY ce.vector <=> %s::vector ASC LIMIT %s"
        )
        qv = _vec_param(seed_vec)
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)
            _prepare_filtered_ann(conn, n)
            rows = conn.execute(sql, (qv, embedder, list(kinds), qv, n)).fetchall()
        region = [
            (
                _row_to_chunk(r[:_BLOCK_END]),
                _row_to_ref(r[_BLOCK_END:_REF_END]),
                1.0 - float(r[_SCORE_IDX]),
            )
            for r in rows
        ]
        return seed_id, region

    # ── angle spray (diverse-cone semantic neighbours) ─────────────

    def chunk_owner_kind(self, chunk_id: int) -> str | None:
        """The owning ref's ``kind`` for one ``chunk_id``, **including
        retired refs** — or ``None`` when no such chunk row exists at all.

        The deliberate counterpart to
        :meth:`~precis.store._refs_ops.RefsOps.resolve_handle`, which
        drops a chunk whose owning ref was soft-deleted: this tells a
        caller *why* the handle failed to resolve — a typo naming nothing
        (``None``) versus a real chunk whose source has since been retired
        (a tombstone). The draft write-path gate
        (``draft/lint.newly_unresolvable_tokens``) uses exactly
        that split to hard-refuse the former while leaving the latter
        advisory."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT r.kind FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
                "WHERE c.chunk_id = %s",
                (chunk_id,),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def chunk_text_by_id(self, chunk_id: int) -> str | None:
        """The body text of one chunk by ``chunk_id`` (live ref, body chunk
        ``ord >= 0``), or ``None`` if absent. Used by the docx→EndNote export
        to embed a cited paper chunk's passage as the citation's traveling
        note (``pc<id>`` handle → the exact cited text)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT c.text FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
                "WHERE c.chunk_id = %s AND c.ord >= 0 AND r.retired_at IS NULL AND "
                + secret_fence("r", path="chunk_text"),
                (chunk_id,),
            ).fetchone()
        return str(row[0]) if row is not None and row[0] is not None else None

    def live_body_text_for_ref(self, ref_id: int) -> list[str]:
        """Live body-chunk text for one live ref, in reading order.

        Unlike ``list_chunks_for_ref``, this also excludes rows retired in
        place. It is the value-expansion path for exact-handle writes."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT c.text FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
                "WHERE c.ref_id = %s AND c.ord >= 0 "
                "AND c.retired_at IS NULL AND r.retired_at IS NULL ORDER BY c.ord",
                (ref_id,),
            ).fetchall()
        return [str(row[0]) for row in rows if row[0] is not None]

    def get_chunk_vector(self, chunk_id: int) -> list[float] | None:
        """Read a chunk's stored embedding under the default embedder.

        Returns ``None`` when the chunk has no ``ok`` embedding row yet
        (worker hasn't run). Used to seed an :meth:`angle_neighbours`
        spray from an existing item (``like=<chunk id>``).
        """
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)
            row = conn.execute(
                "SELECT vector FROM chunk_embeddings "
                "WHERE chunk_id = %s AND embedder = %s AND status = 'ok'",
                (chunk_id, embedder),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        # Route through the shared coercion: pgvector-python >=0.5 returns a
        # non-iterable ``Vector`` here, <0.5 a numpy array. See _coerce_vector.
        return _coerce_vector(row[0])

    def seed_chunk_for_ref(self, ref_id: int) -> int | None:
        """Pick a ref's representative chunk id for ``like=<ref id>``.

        Prefers the ``card_combined`` chunk (``ord=-1``) — the whole-ref
        summary that note-like kinds (memory) embed — and otherwise
        falls back to the lowest-``ord`` embedded body chunk so papers
        seed from their head. Returns the ``chunk_id`` (pair it with
        :meth:`get_chunk_vector` for the seed vector and exclude it from
        the spray), or ``None`` when nothing under this ref is embedded
        yet.
        """
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)
            row = conn.execute(
                "SELECT c.chunk_id "
                "FROM chunks c "
                "JOIN chunk_embeddings ce "
                "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
                "WHERE c.ref_id = %s AND ce.vector IS NOT NULL "
                "  AND ce.status = 'ok' "
                "ORDER BY (c.ord = -1) DESC, c.ord ASC "
                "LIMIT 1",
                (embedder, ref_id),
            ).fetchone()
        return int(row[0]) if row is not None else None

    def angle_neighbours(
        self,
        seed_vec: list[float],
        *,
        angle: float = 1.0,
        n: int = 8,
        kinds: tuple[str, ...] = ("paper", "memory"),
        exclude_chunk_ids: list[int] | None = None,
        rng: random.Random | None = None,
    ) -> list[tuple[ChunkRow, Ref, float]]:
        """``n`` diverse items at cosine ``angle`` from ``seed_vec``.
        Draws ``n`` anchors at the requested cosine
        (:func:`precis.utils.angle.angle_anchors`), ANN-snaps each to its
        nearest not-yet-seen real chunk over ``kinds``, dedups. **Not a
        cluster** — ``n`` points spread around the seed's cone, each
        snapped to a real item (gr690614, §The ``angle``
        spray).

        Card chunks (``ord=-1``) are **included** as snap targets (unlike
        body-only :meth:`search_chunks_semantic`) so a memory's only
        embedded chunk is reachable. Returns ``(block, ref, cosine)``
        where ``cosine=1-cosine_distance`` is the *realised* similarity
        (anisotropy means it rarely equals ``angle`` exactly — expected).
        Empty when the seed is empty/zero."""
        if not seed_vec:
            return []
        anchors = angle_anchors(seed_vec, angle, n, rng=rng)
        seen: set[int] = {int(x) for x in (exclude_chunk_ids or [])}
        out: list[tuple[ChunkRow, Ref, float]] = []
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)
            for w in anchors:
                res = self._nearest_chunk(conn, w, embedder, list(kinds), seen)
                if res is None:
                    continue
                block, ref, dist = res
                seen.add(block.id)
                out.append((block, ref, 1.0 - dist))
        return out

    def _nearest_chunk(
        self,
        conn: Connection,
        vec: list[float],
        embedder: str,
        kinds: list[str],
        exclude: set[int],
    ) -> tuple[ChunkRow, Ref, float] | None:
        """Single nearest embedded chunk to ``vec`` over ``kinds``.

        Card-inclusive (no ``ord >= 0`` filter) so memory cards snap.
        Skips ``exclude`` so an :meth:`angle_neighbours` spray returns
        distinct items across its anchors. Returns ``(block, ref,
        cosine_distance)`` or ``None`` when nothing matches.
        """
        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        clauses = [
            "r.retired_at IS NULL",
            "c.retired_at IS NULL",
            "ce.vector IS NOT NULL",
            "ce.status = 'ok'",
            "r.kind = ANY(%s)",
        ]
        qv = _vec_param(vec)
        params: list[Any] = [qv, embedder, kinds]
        if exclude:
            clauses.append("c.chunk_id <> ALL(%s)")
            params.append(list(exclude))
        params.append(qv)
        sql = (
            f"SELECT {proj}, {_REFS_COLS_ALIASED}, "
            "       (ce.vector <=> %s::vector) AS dist "
            "FROM chunks c "
            "JOIN refs r ON r.ref_id = c.ref_id "
            "JOIN chunk_embeddings ce "
            "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY ce.vector <=> %s::vector ASC LIMIT 1"
        )
        _prepare_filtered_ann(conn, 1)
        row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return _unpack_search_row(row)

    def get_chunk(
        self,
        ref_id: int,
        *,
        pos: int | None = None,
        slug: str | None = None,
        with_embedding: bool = False,
    ) -> ChunkRow | None:
        """Look up a single chunk by ``(ref_id, pos)`` or ``(ref_id, slug)``.

        Slug lookup matches ``chunks.meta->>'slug'``.
        """
        if (pos is None) == (slug is None):
            raise BadInput(
                "get_chunk requires exactly one of pos= or slug=",
                next="get_chunk(ref_id, pos=N)  or  get_chunk(ref_id, slug='PLXDX')",
            )
        if pos is not None:
            where = "c.ref_id = %s AND c.ord = %s"
            params: tuple[Any, ...] = (ref_id, pos)
        else:
            where = "c.ref_id = %s AND (c.meta->>'slug') = %s"
            params = (ref_id, slug)
        where += " AND " + secret_fence_for("c.ref_id", path="get_chunk")
        with self.pool.connection() as conn:
            return _fetch_block_one(conn, where, params, with_embedding=with_embedding)

    def list_chunks_for_ref(
        self,
        ref_id: int,
        *,
        pos_range: tuple[int, int] | None = None,
        with_embedding: bool = False,
        conn: Connection | None = None,
    ) -> list[ChunkRow]:
        """List chunks for a ref, ordered by ord ASC.

        Excludes synthetic card chunks (ord < 0). ``pos_range=(lo, hi)``
        filters inclusively on both ends.
        """
        clauses = [
            "c.ref_id = %s",
            "c.ord >= 0",
            secret_fence_for("c.ref_id", path="list_chunks"),
        ]
        params: list[Any] = [ref_id]
        if pos_range is not None:
            params.extend([pos_range[0], pos_range[1]])
            clauses.append("c.ord BETWEEN %s AND %s")
        where = " AND ".join(clauses)
        with nullcontext(conn) if conn is not None else self.pool.connection() as c:
            return _fetch_chunks(c, where, params, with_embedding=with_embedding)

    def list_chunks_for_ref_by_kind(
        self,
        ref_id: int,
        chunk_kind: str,
        *,
        conn: Connection | None = None,
    ) -> list[ChunkRow]:
        """All chunks of one ``chunk_kind`` on a ref, any ord, ord-ordered.

        ``list_chunks_for_ref``'s ``ord >= 0`` filter hides the kinds
        that live off-body (``paper_note``'s ord<0 note band, cards);
        this is the same read without it, for the code that owns those
        kinds' timelines.
        """
        with nullcontext(conn) if conn is not None else self.pool.connection() as c:
            return _fetch_chunks(
                c,
                "c.ref_id = %s AND c.chunk_kind = %s AND "
                + secret_fence_for("c.ref_id", path="list_chunks"),
                [ref_id, chunk_kind],
                with_embedding=False,
            )

    def figure_chunks_for_ref(self, ref_id: int) -> list[tuple[int, int, str, str]]:
        """One read for ``get(view='figures')``: the ref's live body
        figure chunks and standalone captions without a table label, in ord order,
        as ``(chunk_id, ord, chunk_kind, text)``."""
        table_label = r"^[[:space:]*_]*table[[:space:]]+(s?[0-9]+[a-z]?|[ivxlcdm]+)(?![[:alnum:]])"
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.chunk_id, c.ord, c.chunk_kind, c.text
                  FROM chunks c
                 WHERE c.ref_id = %s AND c.retired_at IS NULL AND c.ord >= 0
                   AND (c.chunk_kind = 'figure'
                        OR (c.chunk_kind = 'caption' AND COALESCE(c.text, '') !~* %s))
                 ORDER BY c.ord
                """,
                (ref_id, table_label),
            ).fetchall()
        return [(int(r[0]), int(r[1]), str(r[2]), str(r[3] or "")) for r in rows]

    def table_chunks_for_ref(
        self, ref_id: int, *, neighbour_window: int = 2
    ) -> tuple[list[tuple[int, int, str, list[str]]], list[tuple[int, int, str]]]:
        """One read for ``get(view='tables')``: the ref's live body
        chunks of ``chunk_kind='table'`` plus every live chunk within
        ``neighbour_window`` ords of one (the caption candidates
        :func:`precis.extract.tables.assign_captions` scans).

        Returns ``(tables, neighbours)`` in ord order — tables as
        ``(chunk_id, ord, text, section_path)``, neighbours as
        ``(chunk_id, ord, text)`` of the *non-table* chunks only
        (table rows land in ``tables``, never both)."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.chunk_id, c.ord, c.chunk_kind, c.text, c.section_path
                  FROM chunks c
                 WHERE c.ref_id = %s AND c.retired_at IS NULL AND c.ord >= 0
                   AND (c.chunk_kind = 'table'
                        OR EXISTS (
                            SELECT 1 FROM chunks t
                             WHERE t.ref_id = c.ref_id
                               AND t.retired_at IS NULL AND t.ord >= 0
                               AND t.chunk_kind = 'table'
                               AND c.ord BETWEEN t.ord - %s AND t.ord + %s))
                 ORDER BY c.ord
                """,
                (ref_id, neighbour_window, neighbour_window),
            ).fetchall()
        tables: list[tuple[int, int, str, list[str]]] = []
        neighbours: list[tuple[int, int, str]] = []
        for chunk_id, ord_, kind, text, section_path in rows:
            if kind == "table":
                tables.append(
                    (
                        int(chunk_id),
                        int(ord_),
                        str(text or ""),
                        [str(s) for s in (section_path or [])],
                    )
                )
            else:
                neighbours.append((int(chunk_id), int(ord_), str(text or "")))
        return tables, neighbours

    def table_like_chunks_for_ref(
        self, ref_id: int, *, limit: int, after_ord: int = -1
    ) -> list[tuple[int, int, str]]:
        """Live body chunks that look like a labeled table but are not
        ``chunk_kind='table'`` (``Table <n>`` caption line, or a pipe
        grid of three or more rows). The ``view='tables'`` fallback
        pointer (gr716568). ``(chunk_id, ord, text)`` in ord order.

        The caption branch mirrors :data:`precis.extract.tables._CAPTION_RE`
        — supplementary ``S<n>`` labels and a closing markdown ``**``
        (``**Table 2** rates``) count, so a caption the recognizer
        accepts is never missed here."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT chunk_id, ord, text
                  FROM chunks
                 WHERE ref_id = %s AND retired_at IS NULL AND ord >= 0 AND ord > %s
                   AND chunk_kind <> 'table'
                   AND (text ~* '(^|\n)[\\s*_#>]*table\\s+[0-9ivxs]+[a-z]?\\s*(\\*\\*|[.:|)-])'
                        OR text ~ '((^|\n)[[:blank:]]*\\|[^\n]*\\|[^\n]*){3}')
                 ORDER BY ord
                 LIMIT %s
                """,
                (ref_id, after_ord, limit),
            ).fetchall()
        return [(int(r[0]), int(r[1]), str(r[2] or "")) for r in rows]

    def chunk_pages(self, ref_id: int, ords: list[int]) -> dict[int, int]:
        """Map body-chunk ``ord`` → ``page_first`` for the given ords.

        Feeds the paper sidebar nav: a semantic / keyword / TOC hit
        carries a chunk ``ord``, and the in-browser PDF viewer jumps to
        the chunk's first page. Chunks with a NULL ``page_first`` (no
        page provenance) are omitted from the map. One batched query.
        """
        if not ords:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ord, page_first FROM chunks "
                "WHERE ref_id = %s AND ord = ANY(%s) AND page_first IS NOT NULL",
                (ref_id, list(ords)),
            ).fetchall()
        return {int(r[0]): int(r[1]) for r in rows}

    def image_blobs_for_ords(
        self, ref_id: int, ords: list[int]
    ) -> dict[int, tuple[int, str, str]]:
        """``ord → (chunk_id, sha256, mime)`` for chunks carrying an image
        blob — a ``chunk_blobs`` row with an ``image/*`` mime.

        The figure-pointer read (gr520326): a caption-only chunk links to
        the image stored on its own or an adjacent figure block. Sha +
        mime only, never ``bytes`` — the blob itself is fetched by the
        ``/files/blob/<sha>`` route via :meth:`chunk_blob_for_ref`.
        """
        wanted = sorted({int(o) for o in ords})
        if not wanted:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT c.ord, c.chunk_id, b.sha256, b.mime FROM chunks c "
                "JOIN chunk_blobs b ON b.chunk_id = c.chunk_id "
                "WHERE c.ref_id = %s AND c.ord = ANY(%s) "
                "AND b.mime LIKE 'image/%%'",
                (ref_id, wanted),
            ).fetchall()
        return {int(r[0]): (int(r[1]), str(r[2]), str(r[3])) for r in rows}

    def chunk_blob_for_ref(self, sha256: str, ref_id: int) -> tuple[bytes, str] | None:
        """``(bytes, mime)`` for a ``chunk_blobs`` row, bound to the ref —
        the ``/files/blob/<sha>`` route's fetch. ``None`` when no blob
        under that sha belongs to that ref (a valid token for a *paper's*
        sha never widens to another ref's chunks)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT b.bytes, b.mime FROM chunk_blobs b "
                "JOIN chunks c ON c.chunk_id = b.chunk_id "
                "WHERE b.sha256 = %s AND c.ref_id = %s LIMIT 1",
                (sha256, ref_id),
            ).fetchone()
        if row is None:
            return None
        return bytes(row[0]), str(row[1])

    def chunk_llm_summaries_for_ref(
        self, ref_id: int, *, pos_range: tuple[int, int] | None = None
    ) -> list[dict[str, Any]]:
        """Per-chunk summary list for the paper reader's rapid-nav sidebar.
        Body chunks (``ord >= 0``) in reading order as ``[{ord, page,
        summary, keywords}]``: ``summary`` is the ``llm-v1`` summary from
        ``chunk_summaries`` (``''`` before the worker reaches it —
        coverage is a deliberate trickle, caller falls back to
        ``keywords``); ``keywords`` is comma-joined KeyBERT terms (first
        12, ``''`` if unrun); ``page`` is ``page_first`` for the PDF jump.

        Mirrors the draft reader's :meth:`block_views`, keyed by ``ord``
        (papers address by ord, not handle) plus page. ``pos_range=(lo,
        hi)`` filters inclusively."""
        from precis.bench import switches as bench_switches

        sw = bench_switches.current()
        # Memory-ablation switches: a layer that is off is not selected.
        kw_col = "c.keywords" if sw.kwd else "NULL::text[]"
        summary_col = (
            """(SELECT s.text FROM chunk_summaries s
                          WHERE s.chunk_id = c.chunk_id
                            AND s.summarizer = 'llm-v1' LIMIT 1)"""
            if sw.summary
            else "NULL::text"
        )
        clauses = ["c.ref_id = %s", "c.ord >= 0"]
        params: list[Any] = [ref_id]
        if pos_range is not None:
            params.extend([pos_range[0], pos_range[1]])
            clauses.append("c.ord BETWEEN %s AND %s")
        where = " AND ".join(clauses)
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT c.ord, c.page_first, {kw_col},
                       {summary_col} AS summary
                  FROM chunks c
                 WHERE {where}
                 ORDER BY c.ord ASC
                """,
                params,
            ).fetchall()
        return [
            {
                "ord": int(ord_),
                "page": int(page) if page is not None else None,
                "summary": (summary or "").strip(),
                "keywords": ", ".join((kws or [])[:12]),
            }
            for ord_, page, kws, summary in rows
        ]

    def chunk_summaries_for(self, ref_id: int, ords: list[int]) -> dict[int, str]:
        """Map body-chunk ``ord`` → ``llm-v1`` summary text for the given ords.

        Batch companion to :meth:`chunk_llm_summaries_for_ref` for the search
        path, which already has the hit ords and only needs the summary to
        display. Ords with no ``llm-v1`` row are omitted (the caller falls
        back to the keyword string). One query.
        """
        if not ords:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.ord, s.text
                  FROM chunks c
                  JOIN chunk_summaries s
                    ON s.chunk_id = c.chunk_id AND s.summarizer = 'llm-v1'
                 WHERE c.ref_id = %s AND c.ord = ANY(%s)
                """,
                (ref_id, list(ords)),
            ).fetchall()
        return {int(ord_): (text or "").strip() for ord_, text in rows if text}

    def chunk_summaries_bulk(
        self, pairs: list[tuple[int, int]]
    ) -> dict[tuple[int, int], str]:
        """Map ``(ref_id, ord)`` → ``llm-v1`` summary text for the given pairs.

        Batch companion to :meth:`chunk_summaries_for` for the cross-kind
        search path, which builds ``(ref_id, ord)`` pairs from the page's
        hits and needs each hit chunk's llm-v1 summary at once. Pairs with
        no summary are omitted (caller falls back to truncated chunk text).
        One query.
        """
        if not pairs:
            return {}
        ref_ids = [p[0] for p in pairs]
        ords = [p[1] for p in pairs]
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT w.ref_id, w.ord, s.text
                  FROM unnest(%s::bigint[], %s::bigint[]) AS w(ref_id, ord)
                  JOIN chunks c
                    ON c.ref_id = w.ref_id AND c.ord = w.ord
                  JOIN chunk_summaries s
                    ON s.chunk_id = c.chunk_id AND s.summarizer = 'llm-v1'
                """,
                (ref_ids, ords),
            ).fetchall()
        return {
            (int(ref_id), int(ord_)): text.strip()
            for ref_id, ord_, text in rows
            if text and text.strip()
        }

    def ref_ids_with_chunks(self, ref_ids: list[int]) -> set[int]:
        """Subset of ``ref_ids`` that have at least one body chunk (ord>=0).

        One batched query for the Papers list's "has chunks" badge /
        filter on the lexical-search path (where the SQL-side
        ``list_refs(has_chunks=...)`` filter isn't available). Missing
        ids simply don't appear in the returned set.
        """
        if not ref_ids:
            return set()
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT ref_id FROM chunks "
                "WHERE ref_id = ANY(%s) AND ord >= 0",
                (list(ref_ids),),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def usable_body_ref_ids(self, ref_ids: list[int]) -> set[int]:
        """Subset of ``ref_ids`` with a body chunk AND no unusable-body tag
        (``body:partial`` / ``body:needs_ocr``). The read-for-question
        gates' "fetched" test; :meth:`ref_ids_with_chunks` stays the raw
        chunk presence check."""
        from precis.store._body_predicate import unusable_body_tag_sql

        if not ref_ids:
            return set()
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT c.ref_id FROM chunks c "
                "WHERE c.ref_id = ANY(%s) AND c.ord >= 0 "
                f"AND NOT {unusable_body_tag_sql('c')}",
                (list(ref_ids),),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def count_usable_chunks(self, ref_id: int) -> int:
        """:meth:`count_chunks`, but 0 for a ref tagged ``body:partial`` /
        ``body:needs_ocr`` (its held text is not the article body)."""
        from precis.store._body_predicate import unusable_body_tag_sql

        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM chunks c WHERE c.ref_id = %s AND c.ord >= 0 "
                f"AND NOT {unusable_body_tag_sql('c')}",
                (ref_id,),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def count_chunks(self, ref_id: int) -> int:
        """Total body chunks on a ref (ord>=0). Tiny indexed count."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id = %s AND ord >= 0",
                (ref_id,),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def chunk_stats_for_ref(self, ref_id: int) -> dict[str, Any]:
        """Chunk counts for one ref, for ``get(view='chunks')`` (gr503059).

        ``total`` counts every live chunk (incl. ``ord < 0`` cards);
        ``body`` counts ``ord >= 0`` only — the pair answers "634 total,
        442 body". ``by_kind`` buckets all chunks by ``chunk_kind``;
        ``by_section`` buckets body chunks by their ``section_path``
        tail (deepest section title; ``(none)`` when the array is
        empty/NULL). Three small indexed GROUP BYs.
        """
        with self.pool.connection() as conn:
            total_row = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            body_row = conn.execute(
                "SELECT count(*) FROM chunks "
                "WHERE ref_id = %s AND retired_at IS NULL AND ord >= 0",
                (ref_id,),
            ).fetchone()
            kind_rows = conn.execute(
                "SELECT chunk_kind, count(*) AS n FROM chunks "
                "WHERE ref_id = %s AND retired_at IS NULL "
                "GROUP BY chunk_kind ORDER BY n DESC, chunk_kind",
                (ref_id,),
            ).fetchall()
            section_rows = conn.execute(
                "SELECT coalesce("
                "  section_path[cardinality(section_path)], '(none)') AS tail, "
                "       count(*) AS n FROM chunks "
                "WHERE ref_id = %s AND retired_at IS NULL AND ord >= 0 "
                "GROUP BY tail ORDER BY n DESC, tail",
                (ref_id,),
            ).fetchall()
        return {
            "total": int(total_row[0]) if total_row else 0,
            "body": int(body_row[0]) if body_row else 0,
            "by_kind": {str(k): int(n) for k, n in kind_rows},
            "by_section": {str(t): int(n) for t, n in section_rows},
        }

    def count_chunks_for_kind(self, kind: str) -> int:
        """Total body chunks (ord>=0) across all live refs of ``kind``.

        One COUNT join so list views (e.g. the paper stats header) can
        report total corpus depth alongside the ref count without an
        agent having to estimate from per-paper counts.
        """
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM chunks c "
                "JOIN refs r ON r.ref_id = c.ref_id "
                "WHERE r.kind = %s AND r.retired_at IS NULL AND c.ord >= 0 AND "
                + secret_fence("r", path="chunk_count"),
                (kind,),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def abstract_previews(
        self, ref_ids: list[int], *, max_chars: int = 900
    ) -> dict[int, str]:
        """Best-effort abstract text per ref, from leading chunks. Most
        Marker-ingested papers carry no publisher abstract in
        ``refs.meta['abstract']`` — the prose lives in the first body
        chunks instead. Used by the web papers list hover card when the
        meta abstract is absent.

        One batched query over leading body chunks (``0 <= ord < 8``,
        excluding bibliography); selection in Python for legibility.
        Preference per ref: (1) a chunk whose ``section_path``/leading
        text marks it abstract (label stripped); (2) first substantial
        leading paragraph (``len >= 200``); (3) longest of the first few
        chunks."""
        if not ref_ids:
            return {}
        sql = (
            "SELECT ref_id, ord, text, section_path FROM chunks "
            "WHERE ref_id = ANY(%s) AND ord >= 0 AND ord < 8 "
            "AND chunk_kind <> 'references' "
            "ORDER BY ref_id, ord"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (list(ref_ids),)).fetchall()
        by_ref: dict[int, list[tuple[str, str]]] = {}
        for rid, _ord, text, section_path in rows:
            # section_path is a TEXT[] (list) at the psycopg edge;
            # flatten to a string for the abstract-marker check.
            sp = (
                " ".join(section_path)
                if isinstance(section_path, list)
                else (section_path or "")
            )
            by_ref.setdefault(int(rid), []).append((text or "", sp))
        out: dict[int, str] = {}
        for rid, items in by_ref.items():
            pick = _pick_abstract_text(items)
            if not pick:
                continue
            if len(pick) > max_chars:
                pick = pick[:max_chars].rstrip() + "…"
            out[rid] = pick
        return out

    def random_embedded_chunk(self) -> tuple[ChunkRow, Ref] | None:
        """Pick one random undeleted body chunk that has an embedding.

        Drives ``get(kind='random')``. Filters mirror Phase-3
        ``search_chunks_semantic``: live ref (``retired_at IS NULL``),
        body chunk (ord>=0), and a present vector in
        ``chunk_embeddings`` for the default embedder.
        """
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)
            sql = (
                "SELECT c.chunk_id AS id, c.ref_id, c.ord AS pos, "
                "       (c.meta->>'slug') AS slug, c.text, c.token_count, "
                "       NULL::vector AS embedding, NULL::text AS density, "
                "       c.meta, c.created_at, c.created_at AS updated_at, "
                "       c.section_path, c.chunk_kind, c.keywords, "
                f"       {_REFS_COLS_ALIASED} "
                "FROM chunks c "
                "JOIN refs r ON r.ref_id = c.ref_id "
                "JOIN chunk_embeddings ce "
                "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
                "  AND ce.status = 'ok' AND ce.vector IS NOT NULL "
                "WHERE r.retired_at IS NULL AND c.ord >= 0 "
                "ORDER BY random() LIMIT 1"
            )
            row = conn.execute(sql, (embedder,)).fetchone()
        if row is None:
            return None
        return _row_to_chunk(row[:_BLOCK_END]), _row_to_ref(row[_BLOCK_END:])

    def update_chunk_density(self, block_id: int, density: Density) -> None:
        """Set the density bucket (sparse/medium/dense) on a chunk.

        v2 stores density as a tag in ``namespace='DENSITY'``. Idempotent:
        delete the prior DENSITY tag for this chunk, then insert the new
        one. Both the tags row (namespace, value) and the chunk_tags
        join row are upserts.
        """
        with self.pool.connection() as conn:
            with conn.transaction():
                # Drop any prior DENSITY tag(s) for this chunk so a
                # bump from sparse→dense doesn't leave both rows.
                conn.execute(
                    "DELETE FROM chunk_tags ct "
                    "USING tags t "
                    "WHERE ct.chunk_id = %s "
                    "  AND ct.tag_id = t.tag_id "
                    "  AND t.namespace = 'DENSITY'",
                    (block_id,),
                )
                tag_id = _upsert_tag(conn, "DENSITY", density)
                conn.execute(
                    "INSERT INTO chunk_tags (chunk_id, tag_id, set_by) "
                    "VALUES (%s, %s, 'system') "
                    "ON CONFLICT (chunk_id, tag_id) DO NOTHING",
                    (block_id, tag_id),
                )

    def update_chunk_embedding(self, block_id: int, embedding: list[float]) -> None:
        """Write a single chunk's embedding — used by background re-embed.

        v2: embeddings live in ``chunk_embeddings``, keyed by
        ``(chunk_id, embedder)``. We upsert into the default embedder's
        slot. ``status='ok'`` and ``attempts`` increment on retry.
        """
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)
            conn.execute(
                "INSERT INTO chunk_embeddings "
                "(chunk_id, embedder, vector, status, attempts) "
                "VALUES (%s, %s, %s, 'ok', 1) "
                "ON CONFLICT (chunk_id, embedder) DO UPDATE "
                "SET vector = EXCLUDED.vector, status = 'ok', "
                "    attempts = chunk_embeddings.attempts + 1",
                (block_id, embedder, embedding),
            )

    def chunks_missing_embeddings(
        self,
        *,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[ChunkRow]:
        """Fetch body chunks that lack an embedding under the default embedder.

        v2: ``chunk_embeddings`` is sparse; a chunk without a row for
        the default embedder is "missing". A row with ``status='failed'``
        also counts as missing so background re-embed retries pick it up.
        """
        clauses = [
            "r.retired_at IS NULL",
            "c.ord >= 0",
            "(ce.vector IS NULL OR ce.status = 'failed')",
        ]
        params: list[Any] = []
        if kind is not None:
            params.append(kind)
            clauses.append("r.kind = %s")
        params.append(limit)
        with self.pool.connection() as conn:
            embedder = self._default_embedder_name(conn)
            # Conv blocks jump the queue. Chat history is "hot" — Asa
            # reads recent turns every preamble build, so the digest
            # tier needs keywords + the search surface needs embeddings
            # ASAP after each turn lands. The CASE expression sorts
            # conv first, everything else FIFO behind.
            sql = (
                "SELECT c.chunk_id AS id, c.ref_id, c.ord AS pos, "
                "       (c.meta->>'slug') AS slug, c.text, c.token_count, "
                "       NULL::vector AS embedding, NULL::text AS density, "
                "       c.meta, c.created_at, c.created_at AS updated_at "
                "FROM chunks c "
                "JOIN refs r ON r.ref_id = c.ref_id "
                "LEFT JOIN chunk_embeddings ce "
                "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY (CASE WHEN r.kind = 'conv' THEN 0 ELSE 1 END), "
                "         c.chunk_id ASC "
                "LIMIT %s"
            )
            rows = conn.execute(sql, [embedder, *params]).fetchall()
        return [_row_to_chunk(r) for r in rows]


# -- module-level helpers ---------------------------------------------------


# Aliased chunk projection used by the fetch helpers. Mirrors
# ``_CHUNKS_COLS_ALIASED`` but written out inline because the
# fetch helpers need to swap the embedding column in/out per call.
# Density is populated via a correlated subquery against
# ``chunk_tags`` + ``tags`` filtered on ``namespace='DENSITY'``;
# embedding is the one slot that varies (NULL::vector when the
# caller doesn't ask, ce.vector when LEFT JOIN'd against
# ``chunk_embeddings``).
_CHUNK_PROJ = (
    "c.chunk_id AS id, c.ref_id, c.ord AS pos, "
    "(c.meta->>'slug') AS slug, c.text, c.token_count, "
    "{embedding} AS embedding, "
    "(SELECT t.value FROM chunk_tags ct "
    "   JOIN tags t ON t.tag_id = ct.tag_id "
    "   WHERE ct.chunk_id = c.chunk_id AND t.namespace = 'DENSITY' "
    "   LIMIT 1) AS density, "
    "c.meta, c.created_at, c.created_at AS updated_at, "
    "c.section_path, c.chunk_kind, c.keywords"
)


def _fetch_block_one(
    conn: Connection,
    where: str,
    params: tuple[Any, ...],
    *,
    with_embedding: bool,
) -> ChunkRow | None:
    """SELECT one chunk row mapped to ChunkRow. with_embedding=True LEFT
    JOINs the default embedder's vector into the projection."""
    if with_embedding:
        embedder_name = _select_default_embedder(conn)
        proj = _CHUNK_PROJ.format(embedding="ce.vector")
        sql = (
            f"SELECT {proj} FROM chunks c "
            "LEFT JOIN chunk_embeddings ce "
            "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
            f"WHERE {where}"
        )
        row = conn.execute(sql, (embedder_name, *params)).fetchone()
    else:
        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        sql = f"SELECT {proj} FROM chunks c WHERE {where}"
        row = conn.execute(sql, params).fetchone()
    return _row_to_chunk(row) if row is not None else None


def _fetch_chunks(
    conn: Connection,
    where: str,
    params: list[Any],
    *,
    with_embedding: bool,
) -> list[ChunkRow]:
    """SELECT many chunk rows ordered by ord ASC. Mirrors
    :func:`_fetch_block_one` projection."""
    if with_embedding:
        embedder_name = _select_default_embedder(conn)
        proj = _CHUNK_PROJ.format(embedding="ce.vector")
        sql = (
            f"SELECT {proj} FROM chunks c "
            "LEFT JOIN chunk_embeddings ce "
            "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
            f"WHERE {where} ORDER BY c.ord ASC"
        )
        rows = conn.execute(sql, [embedder_name, *params]).fetchall()
    else:
        proj = _CHUNK_PROJ.format(embedding="NULL::vector")
        sql = f"SELECT {proj} FROM chunks c WHERE {where} ORDER BY c.ord ASC"
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_chunk(r) for r in rows]


def _select_default_embedder(conn: Connection) -> str:
    row = conn.execute(
        "SELECT name FROM embedders WHERE is_default = TRUE LIMIT 1"
    ).fetchone()
    if row is None:
        raise RuntimeError(
            "no default embedder registered — "
            "migrations/0001_initial.sql seeds bge-m3; check schema"
        )
    return str(row[0])


def _refetch_chunk(conn: Connection, chunk_id: int) -> ChunkRow:
    """Re-read a chunk row with embedding + density projected.

    Used after insert_chunks writes side-table rows so the returned
    ChunkRow carries the post-write state.
    """
    embedder_name = _select_default_embedder(conn)
    sql = (
        "SELECT c.chunk_id AS id, c.ref_id, c.ord AS pos, "
        "       (c.meta->>'slug') AS slug, c.text, c.token_count, "
        "       ce.vector AS embedding, "
        "       (SELECT t.value FROM chunk_tags ct "
        "          JOIN tags t ON t.tag_id = ct.tag_id "
        "          WHERE ct.chunk_id = c.chunk_id "
        "          AND t.namespace = 'DENSITY' LIMIT 1) AS density, "
        "       c.meta, c.created_at, c.created_at AS updated_at, "
        "       c.section_path "
        "FROM chunks c "
        "LEFT JOIN chunk_embeddings ce "
        "  ON ce.chunk_id = c.chunk_id AND ce.embedder = %s "
        "WHERE c.chunk_id = %s"
    )
    row = conn.execute(sql, (embedder_name, chunk_id)).fetchone()
    assert row is not None
    return _row_to_chunk(row)


__all__ = ["ChunkStore"]

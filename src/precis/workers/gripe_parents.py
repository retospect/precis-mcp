"""``gripe_parents`` — pipeline v2 slice 2: potential-duplicate-parent pass
(`me691700` §Intake).

A scheduler :class:`~precis.workers.scheduler.Cadence` (300 s,
fleet-singleton via the lease claim, mirroring ``materialize``) that
fills ``refs.meta.dup_parents`` for gripes whose body embedding has
landed but which carry no ``dup_parents`` key yet. **Key presence is
the marker**: a gripe with no hits gets ``[]`` so the pass never
re-scans it. No model call, no embedder call — one indexed ANN query
per gripe, so filing stays free (Reto 2026-10-25: no model at intake).

Query shape (per spec): the ANN returns chunks, not gripes, and gripes
carry comment chunks too, so ``chunk_kinds=['gripe_body']``, oversample
``3k``, dedupe per ref keeping the best chunk, cut to ``k``. Candidates
are pre-filtered to non-terminal gripes — ``exclude_tags`` on the
terminal pair inside the ANN (a post-filter under-fills), after
:func:`~precis.store._chunks_ops._prepare_filtered_ann` inside
``search_chunks_semantic`` routes ``gripe`` to its partial index.
Exclude self and refs already ``supersedes``-linked to the filing.

The same scan checks open todo asks after the embed worker has indexed their
body. Similarity suggests candidates across both kinds. Folding links an ask
to its keeper via ``blocked-by`` when ruling options are identical and the
asks share a cause: a common open gripe blocker or the factory's review
deny-path routing signal. The grouping link records the cause in its metadata.

Lease (the 0045 lesson, 30766194a — never hold a transaction across
slow work): the claim is one short transaction stamping
``meta.pipeline.claimed_at`` via an atomic conditional ``jsonb_set``
UPDATE (a racing claimant's WHERE re-check loses); the ANN fan-out runs
with no open transaction; a second short transaction per gripe writes
``dup_parents`` and clears ``claimed_at``. A crashed worker's lease
ages out after :data:`_CLAIM_MINUTES` and is re-claimed.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from precis.store._secret_scope import link_fence, secret_fence
from precis.store.types import TODO_BODY_KIND
from precis.todo import blocker_terminal_sql
from precis.todocore import read as todocore_read
from precis.todocore import status as todocore_status
from precis.todorows import body as todorows_body
from precis.todorows import data as todorows_data
from precis.todorows import locks as todorows_locks
from precis.todorows import queues as todorows_queues
from precis.todorows import status as todorows_status
from precis.todorows import tags as todorows_tags
from precis.todorows import tree as todorows_tree
from precis.utils.env import env_float, env_int

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store.store import Store

log = logging.getLogger(__name__)

_K_ENV = "PRECIS_DUP_PARENTS_K"
_FLOOR_ENV = "PRECIS_DUP_PARENTS_FLOOR"

_DEFAULT_K = 8
#: Cosine *similarity* floor (spec: 0.80, expect ~0.85 after
#: calibration). ``search_chunks_semantic`` takes a distance ceiling —
#: cosine distance = 1 − similarity, so 0.80 floors at ``max_distance``
#: 0.20.
_DEFAULT_FLOOR = 0.80

#: Minutes a ``meta.pipeline.claimed_at`` lease lives before another
#: claimant may take the gripe. Generous vs the one-ANN-query work so a
#: live worker never loses a gripe mid-pass; a dead worker's lease
#: re-enters on its own.
_CLAIM_MINUTES = 15

#: Chunk kind the pass reads and queries — the gripe's body, never its
#: comment timeline (``_BODY_KIND`` in ``handlers/gripe.py``).
_BODY_KIND = "gripe_body"

#: Candidate pre-filter: every non-terminal gripe stays (``open``,
#: ``triaged``, ``ready_for_fix``, ``in_review``, ``verify`` — Reto
#: approved non-terminal 2026-10-25); the terminal pair is excluded
#: inside the query. An untagged gripe counts as ``open`` and stays.
_EXCLUDE_TAGS = ("STATUS:done", "STATUS:wontfix")

#: The flood tag (slice 8 mints it) skips the parents pass per §Flood
#: control — the tick folds flood rows into one keeper instead.
_FLOOD_TAG = "flood"
_ASK_FOLD_FLOOR = 0.92
_ASK_TAG = todorows_tags.ruling_ask_sql()
_ASK_OPEN = todorows_status.open_ruling_ask_sql(
    terminal_sql=blocker_terminal_sql(), ask_tag_sql=_ASK_TAG
)


def _k() -> int:
    return env_int(_K_ENV, _DEFAULT_K, lo=1)


def _floor() -> float:
    return env_float(_FLOOR_ENV, _DEFAULT_FLOOR)


@dataclass(slots=True)
class ParentsResult:
    """What one ``gripe_parents`` fire did — logged by the scheduler
    wrapper (``materialize``/``draft_refresh_scan`` convention: the
    cadence's ``ok`` only says the callable didn't raise)."""

    claimed: int = 0
    written: int = 0
    no_hits: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


def _claim_batch(store: Store, limit: int, *, asks: bool = False) -> list[int]:
    """Claim up to ``limit`` eligible gripes in ONE short transaction.

    Eligible: live ``kind='gripe'`` at a non-terminal ``STATUS:``, no
    ``meta.dup_parents`` key, at least one embedded ``gripe_body``
    chunk under the default embedder, not ``flood``-tagged, and no
    live ``pipeline.claimed_at`` lease. The conditional ``jsonb_set``
    UPDATE re-checks the lease at write time, so two workers racing
    the same tick can never both win a gripe.
    """
    with store.tx() as conn:
        cand = todorows_queues.embedded_records_missing_parents(
            conn,
            claim_minutes=_CLAIM_MINUTES,
            flood_tag=_FLOOD_TAG,
            chunk_kind=TODO_BODY_KIND if asks else _BODY_KIND,
            limit=limit,
            kind_sql=_ASK_OPEN if asks else "r.kind = 'gripe'",
            fence_sql=secret_fence("r", path="gripe_parents"),
        )
        if not cand:
            return []
        # Conditional claim: the WHERE re-reads the row's latest
        # committed version under READ COMMITTED, so a racing claimant
        # whose lease committed first fails the lease check and loses.
        # jsonb_set creates only the LAST key in a path, so '{pipeline}'
        # is built by hand: coalesce the existing object (a gripe that
        # already carries triaged_at keeps it), merge claimed_at, then
        # set the pipeline key itself.
        rows = todorows_data.claim_records_missing_parents(
            conn, ref_ids=[int(r[0]) for r in cand], claim_minutes=_CLAIM_MINUTES
        )
    return [int(r[0]) for r in rows]


def _gripe_vector(
    store: Store, ref_id: int, chunk_kind: str = _BODY_KIND
) -> Any | None:
    """The gripe's own ``gripe_body`` embedding (lowest ord chunk —
    there is exactly one per spec'd filing) under the default
    embedder, or ``None`` when the embed worker hasn't reached it."""
    with store.pool.connection() as conn:
        row = todorows_body.first_default_embedding(
            conn, ref_id=ref_id, chunk_kind=chunk_kind
        )
    return row[0] if row else None


def _linked_ids(store: Store, ref_id: int) -> list[int]:
    """ref_ids already ``supersedes``-linked to this gripe (either
    direction) — excluded from its own candidate list."""
    out: set[int] = set()
    for link in store.links_for(ref_id, relation="supersedes"):
        other = link.dst_ref_id if link.src_ref_id == ref_id else link.src_ref_id
        out.add(int(other))
    return sorted(out)


def _status_map(store: Store, ref_ids: list[int]) -> dict[int, str]:
    """``{ref_id: STATUS value}`` for the kept candidates — ONE query
    for the batch (was one ``tags_for`` pool checkout per hit)."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            reader = todocore_read.reader(conn)
            return todocore_status.statuses(reader, ref_ids)
        rows = todorows_status.status_pairs(conn, ref_ids=list(ref_ids))
    return {int(rid): str(val) for rid, val in rows}


def _dup_entries(store: Store, ref_id: int, vec: Any, k: int) -> list[dict[str, Any]]:
    """One ANN query → ``[{id, sim, status}]`` for ``ref_id``.

    ``3k`` rows back (oversample for the per-ref dedupe), best chunk
    per candidate ref, cut to ``k``. Floor, non-terminal pre-filter and
    the self/supersedes exclusions all apply inside
    ``search_chunks_semantic``.
    """
    kept = _nearest(
        store, ref_id, vec, k, kind="gripe", excluded=_linked_ids(store, ref_id)
    )
    statuses = _status_map(store, [rid for rid, _sim in kept])
    return [
        {"id": rid, "sim": round(sim, 4), "status": statuses.get(rid, "open")}
        for rid, sim in kept
    ]


def _nearest(
    store: Store,
    ref_id: int,
    vec: Any,
    k: int,
    *,
    kind: str,
    excluded: list[int] | None = None,
    included: list[int] | None = None,
) -> list[tuple[int, float]]:
    """One best body chunk per ref, ordered by cosine similarity."""
    hits = store.chunks.search_chunks_semantic(
        query_vec=vec,
        kind=kind,
        chunk_kinds=[_BODY_KIND if kind == "gripe" else TODO_BODY_KIND],
        exclude_tags=list(_EXCLUDE_TAGS) if kind == "gripe" else None,
        exclude_ref_ids=[ref_id, *(excluded or [])],
        include_ref_ids=included,
        max_distance=1.0 - _floor(),
        limit=3 * k,
    )
    kept: dict[int, float] = {}
    for _chunk, ref, dist in hits:
        kept.setdefault(ref.id, 1.0 - float(dist))
        if len(kept) >= k:
            break
    return list(kept.items())


def _ask_candidates(
    store: Store, ref_id: int, vec: Any, k: int
) -> list[dict[str, Any]]:
    with store.pool.connection() as conn:
        rows = todorows_queues.older_unfolded_asks(
            conn,
            ref_id=ref_id,
            ask_open_sql=_ASK_OPEN,
            fence_sql=secret_fence("r", path="gripe_parents"),
        )
    asks = (
        _nearest(store, ref_id, vec, k, kind="todo", included=[int(r[0]) for r in rows])
        if rows
        else []
    )
    gripes = _nearest(store, ref_id, vec, k, kind="gripe")
    matches: list[dict[str, Any]] = [
        {"id": rid, "kind": kind, "sim": sim}
        for kind, hits in (("todo", asks), ("gripe", gripes))
        for rid, sim in hits
    ]
    return sorted(matches, key=lambda match: (-match["sim"], match["id"]))


def _ask_cause(ask: dict[str, Any]) -> str | None:
    context = ask.get("context")
    if ask.get("kind") != "ruling" or not isinstance(context, str):
        return None
    if (
        context.startswith("review finding names deny path `")
        and "` (matched `" in context
    ):
        return "review-deny-path-policy"
    return None


def _write_ask_matches(
    store: Store, ref_id: int, matches: list[dict[str, Any]]
) -> bool:
    """Fold only when a close older ask carries independent cause evidence.

    The keeper ask is the blocker on the grouping link, whose metadata
    records the shared cause. Keep individual asks open for per-instance
    answers. A keeper is already checked, so a group has one level of links.
    """
    older = [
        hit["id"]
        for hit in matches
        if hit["kind"] == "todo" and hit["sim"] >= _ASK_FOLD_FLOOR
    ]
    with store.tx() as conn:
        rows = todorows_locks.live_open_ask_metadata(
            conn,
            ref_ids=[ref_id, *older],
            ask_open_sql=_ASK_OPEN,
            fence_sql=secret_fence("r", path="gripe_parents"),
        )
        live = dict(rows)
        if ref_id not in live:
            _release_claim(store, ref_id, conn=conn)
            return False
        source = live[ref_id]
        ask = source.get("ask")
        if isinstance(ask, dict) and ask.get("kind") == "ruling":
            causes: dict[int, set[int]] = {}
            if older:
                for ask_id, gripe_id in todorows_tree.live_gripe_blockers(
                    conn,
                    ref_ids=[ref_id, *older],
                    fence_sql=link_fence(path="gripe_parents"),
                ):
                    causes.setdefault(ask_id, set()).add(gripe_id)
            route_cause = _ask_cause(ask)
            for keeper in sorted(older):
                target = live.get(keeper)
                if not target or target.get("ask_folded"):
                    continue
                other = target.get("ask")
                if (
                    not isinstance(other, dict)
                    or other.get("kind") != "ruling"
                    or not ask.get("options")
                    or other.get("options") != ask.get("options")
                ):
                    continue
                shared_route = (
                    route_cause is not None and _ask_cause(other) == route_cause
                )
                shared_gripe = causes.get(ref_id, set()) & causes.get(keeper, set())
                if not (shared_route or shared_gripe):
                    continue
                if "dup_parents" not in target:
                    # An older candidate is in flight. Retry after its lease
                    # settles so a newer ask cannot become a second keeper.
                    _release_claim(store, ref_id, conn=conn)
                    return False
                store.add_link(
                    src_ref_id=ref_id,
                    dst_ref_id=keeper,
                    relation="blocked-by",
                    set_by="system",
                    meta={
                        "ask_duplicate": True,
                        "cause": route_cause if shared_route else sorted(shared_gripe),
                    },
                    conn=conn,
                )
                store.stamp_ref_meta(ref_id, {"ask_folded": keeper}, conn=conn)
                break
        _write_back(store, ref_id, matches, conn=conn)
    return True


def _drop_lease_sql() -> str:
    """``meta`` minus the lease — and minus ``pipeline`` itself when
    claimed_at was its only key (don't leave ``"pipeline": {}``
    littering the ref). A NULL pipeline falls through to the
    path-delete branch, which is a no-op."""
    return (
        "CASE WHEN coalesce(meta->'pipeline', '{}'::jsonb) - 'claimed_at'"
        "          = '{}'::jsonb THEN meta - 'pipeline'"
        "      ELSE meta #- '{pipeline,claimed_at}' END"
    )


def _write_back(
    store: Store,
    ref_id: int,
    parents: list[dict[str, Any]],
    *,
    conn: Connection | None = None,
) -> None:
    """Second short transaction: ``meta.dup_parents`` in (``[]`` is the
    no-hits marker — key presence, not non-emptiness, means "done") and
    the ``pipeline.claimed_at`` lease out."""
    with store.tx() if conn is None else nullcontext(conn) as conn:
        todorows_data.set_duplicate_parents(
            conn, parents=parents, ref_id=ref_id, drop_lease_sql=_drop_lease_sql()
        )


def _release_claim(
    store: Store, ref_id: int, *, conn: Connection | None = None
) -> None:
    """Drop ``pipeline.claimed_at`` without touching ``dup_parents``."""
    with store.tx() if conn is None else nullcontext(conn) as conn:
        todorows_data.release_pipeline_claim(
            conn, ref_id=ref_id, drop_lease_sql=_drop_lease_sql()
        )


def run_gripe_parents_pass(
    store: Store, batch_size: int, *, asks: bool = False
) -> ParentsResult:
    """One ``gripe_parents`` fire: claim a batch of unchecked gripes or asks,
    run ANN queries with no open transaction, write
    ``meta.dup_parents`` back. A per-gripe fault keeps its lease (it
    re-claims after :data:`_CLAIM_MINUTES`, the backoff clock) and
    doesn't stop the batch."""
    res = ParentsResult()
    claimed = _claim_batch(store, batch_size or 50, asks=asks)
    res.claimed = len(claimed)
    for ref_id in claimed:
        try:
            vec = _gripe_vector(store, ref_id, TODO_BODY_KIND if asks else _BODY_KIND)
            if vec is None:
                # Embedding vanished between claim and fetch (retired
                # chunk) — release the lease only. Without a vector the
                # gripe is ineligible again anyway; if one ever lands it
                # re-claims next fire.
                _release_claim(store, ref_id)
                continue
            if asks:
                parents = _ask_candidates(store, ref_id, vec, _k())
                if not _write_ask_matches(store, ref_id, parents):
                    continue
            else:
                parents = _dup_entries(store, ref_id, vec, _k())
                _write_back(store, ref_id, parents)
            res.written += 1
            if not parents:
                res.no_hits += 1
        except Exception as exc:  # keep the lease: cooldown is the reaper
            res.failed += 1
            handle = f"{'td' if asks else 'gr'}{ref_id}"
            res.errors.append(f"{handle}: {exc}")
            log.warning("gripe_parents: %s failed: %s", handle, exc)
    return res

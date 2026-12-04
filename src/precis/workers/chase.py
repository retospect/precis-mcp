"""run_finding_chase_pass — sibling worker that advances finding chains.

Ref-level worker (sibling function, not a ``WorkerHandler``) — same shape
as ``precis.workers.segment_toc``:

- ``claim_tracing_findings`` — derived-queue claim over ``refs``/
  ``ref_tags`` for ``STATUS:tracing`` findings.
- ``advance_finding`` — one hop per call (frontier → next ref +
  ``derived-from`` link + ``meta.chain`` append, or terminal decision +
  chain-snapshot).
- ``run_finding_chase_pass`` — runner entry point, returns
  ``{claimed, ok, failed}``.

**Deterministic by default** (regex + S2 + chain membership). With
``with_llm=True``/``PRECIS_CHASE_LLM=1``, three :mod:`precis.utils.claude_p`
hooks light up: ``_disambiguate_candidates`` (multi-cite chunks),
``_locate_chunk_in_target`` (confirms the ANN's chunk pick),
``_verify_support_with_caveats`` (records support/caveats/cited-others on
the chain entry). Cost: ~$0.05-$0.10/established finding (3 hops x
~$0.01 Haiku calls); deterministic path is free.

Walks ``links``/``chunks`` directly — never creates ``kind='citation'``
records (user/verifier-subagent authored only), never auto-spawns sibling
findings for caveat-referenced cites.

``taproot_enabled`` (Phase-3 W1 forward bridge, :func:`_taproot_bridge`)
mints/attaches a taproot claim hub off a terminal ``establishes``
verdict — the third of the glossary's three chase passes
(the vocabulary taxonomy under ``tn559460`` "fetch / chase").
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from precis.errors import Conflict
from precis.liveness import drain_requested
from precis.store._mappers import _upsert_tag
from precis.store.revision_context import trust_door
from precis.taproot.canon import (
    TAPROOT_CLAIM,
    TAPROOT_NAMESPACE,
    CanonicalClaim,
    Placement,
    block,
    claim_sha,
    dedup_judge,
    judge_candidate,
    place,
)
from precis.taproot.hub import (
    apply_placement,
    attach_evidence,
    run_retraction_checks,
)
from precis.workers._chase_llm import (
    _disambiguate_candidates,
    _locate_chunk_in_target,
    _verify_support_with_caveats,
)

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)

# Source slug for every event the chase writes to ref_events. Readers
# (`get(kind='finding', view='log')`, cross-ref incident queries) filter
# on this so chase activity is separable from segments / fetcher / etc.
_SOURCE = "chase"

# Taproot Phase-3 W1 forward bridge (mint/attach a claim hub off an
# established finding's terminal verdict). Default-OFF, INDEPENDENT of
# PRECIS_CHASE_LLM: the bridge only fires when this is on *and* the chase
# LLM verdict is available (with_llm=True produced a `verification`), so
# the deterministic chase path is unaffected either way.
_TAPROOT_CHASE_ENV = "PRECIS_TAPROOT_CHASE_ENABLED"


# ── Constants ──────────────────────────────────────────────────────

_STATUS_NAMESPACE = "STATUS"
_TRACING = "tracing"
_ACQUIRING = "acquiring"
_ESTABLISHED = "established"
_DEAD_CHAIN = "dead_chain"
_ABANDONED_WAITING = "abandoned_waiting"
_CYCLE = "cycle"
_MULTI_CANDIDATE = "multi_candidate"


class _NoPinnableChunk(Exception):
    """The paper holds no chunk a claim may pin on (all title-page /
    reference-list / prose-less) — an honest refusal, never a vacuous
    grounding."""


_DERIVED_FROM = "derived-from"
_AWAITS_EVIDENCE = "awaits-evidence"

# The axis:taproot classifier's idempotency-marker namespace
# (axis_pass.py mints it as f"{axis_id.upper()}CASCADE"). Its PRESENCE
# alongside TAPROOT:claim is what distinguishes a classifier-labeled
# *live* finding from a real mint_hub claim hub: mint_hub writes the
# claim tag but NEVER this marker (see the claim-query exclusion below).
_TAPROOT_CASCADE_NS = f"{TAPROOT_NAMESPACE}CASCADE"

# Acquisition-mode give-up reason: a
# dead_chain transition written when every linked awaits-evidence stub is
# fetch-exhausted (see :func:`_stub_exhausted`) past the grace window.
_UNACQUIRABLE = "unacquirable"

#: Tag value marking a hand-fetch ask on the owner's queue (gr635726).
#: The give-up below files a 'Fetch by hand: …' todo per dead acquiring
#: finding, tagged ``want-paper`` + ``waiting-for:<owner>`` so the whole
#: class lists with one tag search — the convention documented in
#: ``precis-user-queue-help``.
_WANT_PAPER_TAG = "want-paper"

# Env override for the acquisition-mode grace window — how long an
# `acquiring` finding may sit on fetch-exhausted stubs before the chase
# gives up on it (flips to `dead_chain(reason=unacquirable)`). Decided
# 2026-08-04 (post-review): env-tunable, default 7 days. Distinct from
# WAITING_ABANDON_AFTER_DAYS below (14d) — that one fires on elapsed time
# alone for the *tracing* arm's frontier-stub wait; this one additionally
# requires every linked stub to be fetch-exhausted (see the module docs
# for the "honest give-up" rationale: age alone isn't enough when the
# stub might still land a PDF).
_ACQUIRE_GRACE_ENV = "PRECIS_ACQUIRE_GRACE_DAYS"
ACQUIRE_GRACE_DAYS_DEFAULT = 7.0

# Backoff for findings stuck on a chunk-less frontier stub. When
# ``advance_finding`` returns ``"waiting"`` it leaves STATUS:tracing
# unchanged, so without a backoff the claim re-picks the same finding
# every pass (per minute, per cluster node) and floods ref_events with
# identical ``waiting`` rows — observed at >1000/day on a handful of
# refs. We skip a finding whose most-recent chase event is a
# ``waiting`` newer than the effective window; a finding that last
# *advanced* (or any non-waiting outcome) is never suppressed, so real
# progress stays prompt.
#
# The window is *exponential*, mirroring the OA fetcher
# (``fetch_oa.claim_stubs_to_fetch``): the effective wait doubles per
# consecutive ``waiting`` outcome — ``base * 2^(waits-1)`` capped at
# :data:`WAITING_BACKOFF_MAX_MINUTES`. A flat window re-polls a
# never-arriving stub once an hour *forever* (24/day/ref); the
# frontier stub's own PDF fetch backs off to monthly, so chase
# re-poking it hourly is pure waste. With the exponential window a
# finding that keeps waiting settles to ~one poll/day instead. The run
# resets to ``base`` the moment the finding makes any progress.
WAITING_BACKOFF_MINUTES = 60

# Cap on the exponential waiting window. 1440 min = 24h: after ~5
# consecutive waits (60→120→240→480→960→capped) a stuck finding polls
# at most once a day, which still picks up a late-arriving stub PDF
# within a day while killing the per-minute flood.
WAITING_BACKOFF_MAX_MINUTES = 1440

# Terminal give-up. A one-a-day re-poke is cheap insurance for a stub
# whose PDF is merely late — but some frontier stubs *never* get a PDF
# (no OA version, withdrawn, paywalled forever), and re-poking those
# once a day in perpetuity is pure noise that keeps the finding in the
# tracing pool and the ``(ref_id, 'chase')`` pair ticking forever. Once
# a finding has been *continuously* waiting (no intervening progress)
# for this many days we abandon it: flip STATUS:tracing → dead_chain so
# it leaves the claim pool entirely. The threshold is measured in
# wall-clock age of the consecutive-waiting run, NOT a waits count, so
# a pre-fix spin-loop burst (hundreds of `waiting` rows in an hour)
# can't trip it early — only genuine multi-week starvation does.
WAITING_ABANDON_AFTER_DAYS = 14.0

# Inline citation patterns. Numbered bracket form is the most common
# and the cheapest to map (positional into S2's references list).
_NUMBERED_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
# Author-year form — Miller et al. 2020 / (Miller 2020) / etc.
_AUTHOR_YEAR_RE = re.compile(
    r"""
    \(?
    ([A-Z][a-zA-Z']{1,30}(?:\s+et\s+al\.?)?(?:\s+and\s+[A-Z][a-zA-Z']{1,30})?)
    [,\s]+
    (\d{4})[a-z]?
    \)?
    """,
    re.VERBOSE,
)


# ── Result types ───────────────────────────────────────────────────


@dataclass(frozen=True)
class FindingRow:
    """The minimal claim-batch shape per finding."""

    ref_id: int
    title: str
    meta: dict[str, Any]
    #: STATUS tag value at claim time — ``'tracing'`` or ``'acquiring'``
    #: (the acquisition-mode mint). Decides which arm of
    #: :func:`advance_finding` runs. Defaults to ``'tracing'`` when no
    #: STATUS tag is found (defensive; shouldn't happen for a row this
    #: query claims).
    status: str = _TRACING


@dataclass
class PassResult:
    """Counts per chase pass for observability."""

    claimed: int = 0
    advanced: int = 0  # made a hop
    terminated: int = 0  # established a chain
    dead: int = 0  # tagged STATUS:dead_chain
    multi: int = 0  # tagged STATUS:multi_candidate
    cycled: int = 0  # tagged STATUS:cycle
    waiting: int = 0  # frontier stub still has no chunks (no-op pass)
    failed: int = 0  # exception escaped advance_finding


@dataclass
class _Event:
    """Per-pass event the chase builds up and writes to ref_events.

    Mutated as ``advance_finding`` learns things. The runner flushes
    one row per pass via ``store.append_event`` with these fields
    spread across the dedicated columns (``ts``, ``duration_ms``,
    ``cost_usd``) and the rest in ``payload``.
    """

    decision: str = ""  # set at the return point
    frontier: dict[str, Any] = field(default_factory=dict)
    next: dict[str, Any] | None = None  # set on hop / multi
    reason: str | None = None  # set on dead
    inline_cites_detected: list[str] = field(default_factory=list)
    llm: dict[str, Any] | None = None  # {"hook": ..., "cost_usd": ..., "model": ...}
    cost_usd: float | None = None
    error: str | None = None  # set on failed


# ── Claim query ────────────────────────────────────────────────────


def claim_tracing_findings(
    conn: Connection,
    *,
    limit: int,
    waiting_backoff_minutes: int = WAITING_BACKOFF_MINUTES,
    waiting_backoff_max_minutes: int = WAITING_BACKOFF_MAX_MINUTES,
) -> list[FindingRow]:
    """Lock and return up to ``limit`` ``STATUS:tracing`` OR
    ``STATUS:acquiring`` findings.

    Widened for acquisition-mode findings: this is the *sole* feeder
    of :func:`advance_finding`, so an
    ``acquiring`` row that isn't claimed here never reaches its arm —
    the claim query is the load-bearing half of making that arm
    reachable in the real worker loop, not just in a hand-built unit
    test. Each returned :class:`FindingRow` carries its own ``status``
    so :func:`advance_finding` dispatches to the right arm.

    ``FOR UPDATE OF r SKIP LOCKED`` lets concurrent chase workers
    coexist — each one claims a disjoint subset. The lock is held
    for the lifetime of the *outer* transaction; the caller is
    responsible for committing per-finding so the lock window stays
    short.

    Findings whose most-recent chase event is a ``waiting`` newer than
    the *effective* backoff window are skipped: their frontier stub
    still has no chunks, so re-walking them every pass is a pure no-op
    that only churns ref_events. The window is **exponential** — it
    doubles per consecutive ``waiting`` outcome,
    ``waiting_backoff_minutes * 2^(waits-1)`` capped at
    ``waiting_backoff_max_minutes`` (see :data:`WAITING_BACKOFF_MINUTES`
    / :data:`WAITING_BACKOFF_MAX_MINUTES`). The ``waits`` count is the
    run of ``waiting`` events since the finding's last non-waiting
    outcome, so any progress resets the backoff to ``base``. Any other
    most-recent outcome (or none yet) leaves the finding eligible, so a
    chain that just advanced keeps moving promptly. This same
    per-``ref_id`` backoff — keyed on ``source='chase'`` regardless of
    *why* a finding is waiting — also throttles an ``acquiring`` finding
    whose linked stub(s) have no chunks yet (:func:`_advance_acquiring`
    returns the same ``"waiting"`` outcome), and its accumulated age
    feeds the acquisition-mode grace-window give-up check.

    Excludes a *real* ``mint_hub`` claim hub — ``TAPROOT:claim`` with NO
    ``TAPROOTCASCADE`` marker. A hub mints ``STATUS:canonical`` (already
    off this ``STATUS:tracing`` filter), but the tag exclusion stays as a
    belt-and-suspenders guard for a *mis-statused* hub: one that somehow
    carried ``STATUS:tracing`` would otherwise re-claim + die as an
    empty-chain ``dead_chain`` every pass (gripe 175806). Crucially it
    excludes ONLY the marker-less (mint_hub) claim tag: the
    ``axis:taproot`` classifier stamps ``TAPROOT:claim`` + a
    ``TAPROOTCASCADE`` marker onto a *live* tracing finding that owns a
    real chase chain, and those must stay claimable or they freeze —
    neither chased nor canonical (OPEN-ITEMS §axis:taproot
    promote-and-freeze). Real hubs are chased by the taproot seniority
    derivation, not this worker.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")

    rows = conn.execute(
        """
        SELECT r.ref_id, r.title, r.meta,
               COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                   WHERE rt.ref_id = r.ref_id AND t.namespace = %(status_ns)s
                   LIMIT 1),
                 %(tracing)s
               ) AS status
          FROM refs r
          LEFT JOIN LATERAL (
                SELECT e.event, e.ts FROM ref_events e
                 WHERE e.ref_id = r.ref_id AND e.source = %(source)s
                 ORDER BY e.ts DESC
                 LIMIT 1
          ) last_chase ON TRUE
          LEFT JOIN LATERAL (
                -- Run of consecutive ``waiting`` events since the last
                -- non-waiting chase outcome — the backoff "attempt"
                -- count. Resets to 0 the moment the finding advances
                -- (or hits any terminal/other outcome), so a chain that
                -- starts moving again is not penalised by old waits.
                SELECT count(*)::int AS waits FROM ref_events e
                 WHERE e.ref_id = r.ref_id AND e.source = %(source)s
                   AND e.event = 'waiting'
                   AND e.ts > COALESCE(
                         (SELECT max(e2.ts) FROM ref_events e2
                           WHERE e2.ref_id = r.ref_id
                             AND e2.source = %(source)s
                             AND e2.event <> 'waiting'),
                         '-infinity'::timestamptz
                       )
          ) wait_run ON TRUE
         WHERE r.kind = 'finding'
           AND r.retired_at IS NULL
           -- Filing diffs already link their two public sources. They
           -- enter as generated findings and wait for explicit review.
           AND (r.meta->'edgar_section_delta') IS DISTINCT FROM 'true'::jsonb
           AND (
                 EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = %(status_ns)s
                      AND t.value = ANY(%(statuses)s)
                 )
                 -- Revive a give-up: ``abandoned_waiting`` only meant the
                 -- frontier stub had no chunks for 14 days. Once the
                 -- frontier has body chunks the reason is gone, so the
                 -- finding is claimable again (advance_finding flips it
                 -- back to tracing). Other dead reasons stay dead.
                 OR (
                   EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = %(status_ns)s
                        AND t.value = %(dead)s
                   )
                   AND r.meta->>'dead_reason' = %(abandoned)s
                   AND EXISTS (
                     SELECT 1 FROM chunks c
                      WHERE c.ref_id = (r.meta->'chain'->-1->>'ref_id')::bigint
                        AND c.ord >= 0
                   )
                 )
               )
           -- Skip a REAL mint_hub claim hub (empty chain, not a chase-
           -- owned chain) so it can't re-claim + die as an empty-chain
           -- dead_chain every pass (gripe 175806). A real hub carries
           -- TAPROOT:claim written by mint_hub, which never writes a
           -- TAPROOTCASCADE marker. The axis:taproot CLASSIFIER, by
           -- contrast, writes TAPROOT:claim + TAPROOTCASCADE *together*
           -- onto a live STATUS:tracing finding that DOES own a real
           -- chase chain — excluding those froze the Malthus-draft
           -- claims out of the lifecycle (not chased, never canonical;
           -- OPEN-ITEMS §axis:taproot promote-and-freeze). So exclude
           -- only TAPROOT:claim that has NO cascade marker (= a mint_hub
           -- hub); a claim-tag carrying the marker stays claimable.
           AND NOT (
                 EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = %(taproot_ns)s
                      AND t.value = %(taproot_claim)s
                 )
                 AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = %(cascade_ns)s
                 )
               )
           -- Skip only findings whose *most recent* chase outcome is a
           -- ``waiting`` still inside the exponential window. COALESCE
           -- makes the predicate NULL-safe: a finding with no chase
           -- events yet (the common case) has last_chase.* = NULL, the
           -- inner expression is NULL, and without the COALESCE
           -- ``NOT NULL`` would drop the row from the claim entirely.
           AND NOT COALESCE(
                 last_chase.event = 'waiting'
                 AND last_chase.ts > now() - (
                       LEAST(
                         %(base)s::double precision
                           -- Clamp the exponent before POWER: a finding
                           -- stuck in ``waiting`` for >~1024 cycles makes
                           -- ``2^(waits-1)`` overflow double precision and
                           -- Postgres raises ``value out of range``,
                           -- crashing the whole chase pass every loop. The
                           -- window is already pinned at ``cap`` once
                           -- ``base * 2^n >= cap`` (n≈5 for the defaults),
                           -- so clamping the exponent at 60 is
                           -- behaviour-preserving and overflow-proof.
                           * POWER(2, LEAST(GREATEST(wait_run.waits - 1, 0), 60)),
                         %(cap)s::double precision
                       ) * INTERVAL '1 minute'
                     ),
                 FALSE
               )
         ORDER BY r.ref_id
         LIMIT %(limit)s
           FOR UPDATE OF r SKIP LOCKED
        """,
        {
            "source": _SOURCE,
            "status_ns": _STATUS_NAMESPACE,
            "tracing": _TRACING,
            "statuses": [_TRACING, _ACQUIRING],
            "dead": _DEAD_CHAIN,
            "abandoned": _ABANDONED_WAITING,
            "taproot_ns": TAPROOT_NAMESPACE,
            "taproot_claim": TAPROOT_CLAIM,
            "cascade_ns": _TAPROOT_CASCADE_NS,
            "base": float(waiting_backoff_minutes),
            "cap": float(waiting_backoff_max_minutes),
            "limit": limit,
        },
    ).fetchall()
    return [
        FindingRow(
            ref_id=int(r[0]), title=str(r[1]), meta=dict(r[2] or {}), status=str(r[3])
        )
        for r in rows
    ]


# ── Per-finding logic ──────────────────────────────────────────────


def advance_finding(
    conn: Connection,
    store: Store,
    finding: FindingRow,
    *,
    with_llm: bool = False,
    taproot_enabled: bool = False,
    taproot_embedder: Any = None,
) -> tuple[str, _Event]:
    """Advance one finding by at most one hop.

    Returns ``(outcome, event)`` — the outcome string (``"advanced"``
    / ``"terminated"`` / ``"dead"`` / ``"multi"`` / ``"cycle"`` /
    ``"waiting"``) plus the populated :class:`_Event` the runner
    flushes to ``ref_events``.

    Dispatches on ``finding.status`` first: an ``acquiring`` finding
    (the acquisition-mode mint) runs :func:`_advance_acquiring` —
    poll its linked ``awaits-evidence`` stubs, ground on the first one
    that gains chunks, or give up once every stub is fetch-exhausted
    past the grace window — never the ``tracing`` logic below (an empty
    ``meta.chain`` is expected and NOT ``dead_chain`` for this arm,
    unlike the tracing arm's own empty-chain check just below).

    ``taproot_enabled`` (Phase-3 W1 forward bridge) mints/attaches a
    taproot claim hub off the terminal verdict when a chain establishes
    -- see :func:`_taproot_bridge`. Only takes effect together with
    ``with_llm`` (the bridge needs the LLM ``verification`` verdict);
    ``taproot_embedder`` is the ``.embed_one``-shaped embedder
    :func:`precis.taproot.canon.block` needs — ``None`` degrades the
    bridge to a no-op (logged), never a crash. The SAME embedder is
    reused (also degrading to a lexical fallback on ``None``) by
    :func:`_advance_acquiring`'s claim-text grounding search — it's a
    general block-embedder, not taproot-specific, despite the name.
    """
    ev = _Event()
    if finding.status == _ACQUIRING:
        return _advance_acquiring(
            conn, store, finding, ev, with_llm=with_llm, embedder=taproot_embedder
        )
    if finding.status == _DEAD_CHAIN:
        # Revived abandoned_waiting finding (see claim_tracing_findings):
        # back to tracing, dropping the stale dead_reason.
        _set_status(conn, finding.ref_id, _TRACING)
    chain = list(finding.meta.get("chain") or [])
    if not chain:
        _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason="empty_chain")
        ev.reason = "empty_chain"
        return "dead", ev

    frontier = chain[-1]
    frontier_ref_id = int(frontier["ref_id"])
    frontier_ord = frontier.get("ord")
    ev.frontier = {"ref_id": frontier_ref_id, "ord": frontier_ord}

    # Resolve the frontier ref. Soft-deleted → dead chain.
    target = _fetch_ref(conn, frontier_ref_id)
    if target is None:
        _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason="target_deleted")
        ev.reason = "target_deleted"
        return "dead", ev

    # Stub paper with no chunks yet → waiting (no-op pass), unless the
    # finding has been starving on this frontier long enough that we
    # give up (see :data:`WAITING_ABANDON_AFTER_DAYS`). Abandoning flips
    # STATUS:tracing → dead_chain so the finding leaves the tracing pool
    # instead of re-polling ~once a day forever.
    target_chunks = _fetch_chunks(conn, frontier_ref_id)
    if not target_chunks:
        waits, run_age_days = _waiting_run_stats(conn, finding.ref_id)
        if run_age_days >= WAITING_ABANDON_AFTER_DAYS:
            _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason=_ABANDONED_WAITING)
            ev.reason = _ABANDONED_WAITING
            ev.frontier["waited_days"] = round(run_age_days, 1)
            ev.frontier["waits"] = waits
            return "dead", ev
        return "waiting", ev

    # Locate the relevant chunk in the target paper. A finding may
    # carry its own grounding pin — a ``derived-from`` edge into this
    # ref with ``dst_chunk_id`` set (``put(cited_in='slug~N')``, or a
    # reader grounding a finding on a chunk of its own source paper,
    # e.g. the kin-evidence/local-serving-node mint shape ``derived-from pa…`` +
    # ``derived-from pa…~ord``). The pin is the mint's own grounding
    # assertion, so it wins the selection over the lexical heuristic.
    pinned = _pinned_derived_chunks(conn, finding.ref_id, frontier_ref_id)
    target_chunk = _select_target_chunk(
        target_chunks, frontier_ord, finding, with_llm=with_llm, pinned=pinned
    )
    if target_chunk is None:
        _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason="no_target_chunk")
        ev.reason = "no_target_chunk"
        return "dead", ev

    chunk_id, chunk_ord, chunk_text = target_chunk
    ev.frontier["chunk_id"] = chunk_id
    ev.frontier["resolved_ord"] = chunk_ord
    # Resolving TO a chunk the finding itself pins means the chain has
    # arrived: the claim was asserted OF this chunk, so the inline
    # cites inside it belong to the claim's subject — they are not a
    # next hop the finding must walk (gr510556: findings grounded on
    # their own source paper died ``no_resolvable_cite`` because the
    # no-LLM terminal proxy forced a hop into an unresolvable cite).
    grounded = chunk_id in pinned
    if grounded:
        ev.frontier["grounded"] = True

    # Inline cite scan on the target chunk text.
    inline_cites = _detect_inline_cites(chunk_text)
    ev.inline_cites_detected = inline_cites

    verification = None
    if with_llm:
        verification = _verify_support_with_caveats(
            claim=_claim_body(conn, finding.ref_id),
            scope=finding.meta.get("scope") or {},
            target_cite_key=target.get("slug") or f"ref:{frontier_ref_id}",
            target_chunk_ord=chunk_ord,
            target_chunk_text=chunk_text,
        )
        chain[-1] = dict(chain[-1])
        chain[-1]["chunk_id"] = chunk_id
        chain[-1]["ord"] = chunk_ord
        if verification:
            chain[-1]["verification"] = verification
            ev.llm = {
                "hook": "verify",
                "supports": verification.get("supports"),
                "caveats_n": len(verification.get("caveats") or []),
                "cited_others_n": len(verification.get("cited_others") or []),
            }

    terminal_flag = (
        not inline_cites if verification is None else bool(verification.get("terminal"))
    )
    # A chain establishes only on a STANCE verdict of at least "partial":
    # the terminal chunk must actually support the claim, not merely be
    # where the inline cites ran out. A "no" verdict is not terminal — the
    # walk continues on this chunk's cited_others like any non-terminal
    # hop (and dies honestly on no_resolvable_cite when it can't). The
    # deterministic path (verification is None) has no verdict to read and
    # keeps the inline-cites rule. ``grounded`` adds the mint's own
    # chunk-pin as a second terminal condition — a verdict of "no" on a
    # pinned chunk still walks/dies, the pin asserts support, it does
    # not prove it.
    supported = verification is not None and str(
        verification.get("supports") or ""
    ) in ("yes", "partial")
    is_terminal = (terminal_flag or grounded) and (verification is None or supported)

    if is_terminal:
        # Record the terminal landing on the last hop — the
        # deterministic path resolves chunk_id/ord only here (the
        # with_llm path already wrote the same resolved values above).
        chain[-1] = {**chain[-1], "chunk_id": chunk_id, "ord": chunk_ord}
        if supported:
            _reground_derived_link(conn, finding.ref_id, frontier_ref_id, chunk_id)
        _snapshot_chain(conn, store, finding.ref_id, chain)
        if taproot_enabled and verification is not None:
            _taproot_bridge(
                conn,
                store,
                finding,
                chain=chain,
                verification=verification,
                target=target,
                chunk_ord=chunk_ord,
                embedder=taproot_embedder,
            )
        return "terminated", ev

    s2_refs_loaded = _load_s2_references(target.get("identifiers") or {})
    next_target = _pick_next_hop(
        inline_cites=inline_cites,
        s2_references=s2_refs_loaded,
        with_llm=with_llm,
        chunk_text=chunk_text,
    )

    if next_target is None:
        _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason="no_resolvable_cite")
        ev.reason = "no_resolvable_cite"
        return "dead", ev
    if isinstance(next_target, _MultiCandidate):
        _set_status(conn, finding.ref_id, _MULTI_CANDIDATE)
        _record_candidates(conn, store, finding.ref_id, next_target.candidates)
        ev.next = {"candidates": len(next_target.candidates)}
        return "multi", ev

    next_ref_id = _resolve_or_create_stub(conn, store, next_target)
    if next_ref_id is None:
        _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason="no_external_id")
        ev.reason = "no_external_id"
        return "dead", ev

    if any(int(h["ref_id"]) == next_ref_id for h in chain):
        _set_status(conn, finding.ref_id, _CYCLE)
        ev.next = {"ref_id": next_ref_id, "would_cycle": True}
        return "cycle", ev

    if supported:
        _reground_derived_link(conn, finding.ref_id, frontier_ref_id, chunk_id)
    chain.append({"ref_id": next_ref_id, "chunk_id": None, "ord": None})
    store.add_link(
        src_ref_id=finding.ref_id,
        dst_ref_id=next_ref_id,
        dst_pos=None,
        relation=_DERIVED_FROM,
        conn=conn,
    )
    store.update_ref(finding.ref_id, meta_patch={"chain": chain}, conn=conn)
    ev.next = {"ref_id": next_ref_id}
    return "advanced", ev


# ── Acquisition-mode arm (acquiring-finding grounding) ────────────────


def _acquire_grace_days() -> float:
    """The acquisition-mode give-up grace window, in days.

    Reads :data:`_ACQUIRE_GRACE_ENV` (``PRECIS_ACQUIRE_GRACE_DAYS``);
    falls back to :data:`ACQUIRE_GRACE_DAYS_DEFAULT` (7) on unset or
    unparseable input. Read fresh per call (not cached) so a live env
    change (or a test's monkeypatch) takes effect on the next pass.
    """
    raw = os.environ.get(_ACQUIRE_GRACE_ENV)
    if not raw:
        return ACQUIRE_GRACE_DAYS_DEFAULT
    try:
        return float(raw)
    except ValueError:
        return ACQUIRE_GRACE_DAYS_DEFAULT


def _stub_exhausted(conn: Connection, stub_ref_id: int) -> bool:
    """Fetch-exhaustion judgment for one ``awaits-evidence`` stub.

    True when the stub has **no fetchable identifier at all** (doi /
    arxiv / s2 — the same trio :mod:`precis.store._stub_predicate` uses;
    a bare title+url stub never even enters ``fetch_oa``'s claim query,
    so it's exhausted from the moment it's minted), OR ``fetch_oa`` has
    already run **at least one** cascade attempt against it that came up
    empty (any ``source LIKE 'fetcher:%'`` ref_event whose ``event`` is
    NOT ``fetch_ok``) and it still carries no PDF.

    **A ``fetch_ok`` event always means NOT exhausted**, checked first
    and unconditionally — regardless of grace-window age or any earlier
    failed leg. ``fetch_ok`` means a leg downloaded the PDF into the
    watch inbox; ingest (``precis ingest --watch`` → ``precis_add`` →
    ``register_aliases_and_maybe_upgrade``) runs as a LATER, separate
    pass that sets ``refs.pdf_sha256`` and writes the chunks this
    function's caller is polling for. Without this check, a stub whose
    PDF landed but hasn't been ingested yet reads as indistinguishable
    from a stub every leg failed on — and if the grace window had
    already elapsed (e.g. a sibling ``wants=`` stub failed earlier), the
    acquiring arm would fire ``dead_chain(unacquirable)`` the instant
    before evidence actually arrives: silent, permanent loss right as
    the claim was about to be grounded. Picked "exclude fetch_ok from
    tried" over a ``refs.pdf_sha256 IS NULL`` co-condition because
    ``pdf_sha256`` isn't set until ingest completes — the same later
    step that lands chunks — so it can't distinguish
    "PDF fetched, awaiting ingest" from "never fetched" either; the
    ``fetch_ok`` event is the fetch cascade's own, immediate signal.

    This is deliberately NOT the same thing as "``fetch_oa`` has given
    up" — it never does; a closed-access stub just backs off to a
    monthly retry forever (see ``fetch_oa.claim_stubs_to_fetch``), since
    a paper can become OA later. This is a SEPARATE, acquiring-arm-only
    judgment about whether continuing to poll the *finding* is still
    honest hope, feeding the grace-window give-up in
    :func:`_advance_acquiring` — the stub itself is untouched either way
    and stays in the hand-download queue (``f971f012``).
    """
    row = conn.execute(
        """
        SELECT
            EXISTS (SELECT 1 FROM ref_identifiers
                     WHERE ref_id = %(rid)s
                       AND id_kind IN ('doi', 'arxiv', 's2')) AS has_id,
            EXISTS (SELECT 1 FROM ref_events
                     WHERE ref_id = %(rid)s
                       AND source LIKE 'fetcher:%%'
                       AND event <> 'fetch_ok') AS tried_and_failed,
            EXISTS (SELECT 1 FROM ref_events
                     WHERE ref_id = %(rid)s
                       AND source LIKE 'fetcher:%%'
                       AND event = 'fetch_ok') AS fetch_succeeded
        """,
        {"rid": stub_ref_id},
    ).fetchone()
    if row is None:
        return True
    has_id, tried_and_failed, fetch_succeeded = (
        bool(row[0]),
        bool(row[1]),
        bool(row[2]),
    )
    if fetch_succeeded:
        return False  # PDF fetched, ingest pending -- never exhausted
    return (not has_id) or tried_and_failed


#: How many pinnable candidates the acquiring arm's verifier may judge
#: before the stub is shelved (``rejected_stubs``). The grounding pick
#: is a top-1 heuristic — semantic when an embedder is wired, lexical
#: overlap otherwise — so a single "no" verdict used to condemn the
#: whole paper: the claim's real evidence often sits a few chunks past
#: the pick (gr517168: three findings stalled in ``acquiring`` on stubs
#: whose full text had landed, each rejected on one judged chunk).
#: Verify calls are paid and sequential, so the shortlist stays small
#: and stops at the first ``yes``/``partial``.
_GROUNDING_CANDIDATES = 3


def _grounding_candidates(
    store: Store,
    embedder: Any,
    claim_text: str,
    stub_ref_id: int,
    chunks: list[tuple[int, int, str]],
) -> list[tuple[int, int, str]]:
    """Ordered grounding candidates in a freshly-grounded stub:
    ``[(chunk_id, ord, text)]``, best first, capped at
    :data:`_GROUNDING_CANDIDATES`.

    Claim-text embedding search (:meth:`~precis.store.Store.search_chunks`
    ``mode='semantic'``, scoped to the stub) over the paper's own chunks
    when ``embedder`` is available — the "existing grounding machinery"
    the acquisition-mode design calls for — followed by the lexical
    claim-overlap ranking :func:`_select_target_chunk` uses for the
    ordinary chase, deduplicated. Degrades to the lexical ranking alone
    when there's no embedder or the search errors — never a hard failure
    (mirrors the taproot forward bridge's own embedder-unavailable
    degrade).

    Candidates are restricted to pinnable chunks
    (:func:`_pinnable_chunks`): a grounding pin on a title page or a
    reference list is refused the same way the tracing arm refuses it.
    """
    chunks = _pinnable_chunks(chunks)
    if not chunks:
        raise _NoPinnableChunk
    out: list[tuple[int, int, str]] = []
    if embedder is not None and claim_text.strip():
        try:
            query_vec = embedder.embed_one(claim_text)
            hits = store.chunks.search_chunks(
                q=claim_text,
                query_vec=query_vec,
                mode="semantic",
                kind="paper",
                scope_ref_id=stub_ref_id,
                limit=_GROUNDING_CANDIDATES,
            )
            by_id = {c[0]: c for c in chunks}
            out = [by_id[b.id] for b, _ref, _score in hits if b.id in by_id]
        except Exception:  # pragma: no cover — defensive
            log.warning(
                "chase: acquire-arm embedding search failed for stub "
                "ref_id=%s, falling back to lexical",
                stub_ref_id,
                exc_info=True,
            )
    ranked = chunks
    claim_tokens = _tokenize(claim_text)
    if claim_tokens:
        ranked = sorted(
            chunks,
            key=lambda c: _overlap(claim_tokens, _tokenize(c[2])),
            reverse=True,
        )
    seen = {c[0] for c in out}
    out.extend(c for c in ranked if c[0] not in seen)
    return out[:_GROUNDING_CANDIDATES]


def _ground_on_stub(
    conn: Connection,
    store: Store,
    finding: FindingRow,
    ev: _Event,
    *,
    stub_ref_id: int,
    chunks: list[tuple[int, int, str]],
    with_llm: bool,
    embedder: Any,
) -> tuple[str, _Event] | None:
    """Seed the finding's chain at the grounded stub and flip
    ``acquiring`` → ``tracing`` so the normal lifecycle proceeds on the
    next pass (one hop per call, matching the tracing arm's own
    discipline).

    Returns ``None`` when the stub is *rejected* instead of grounded:
    every shortlisted pinnable chunk drew a STANCE ``no`` verdict (the
    acquiring→established path requires at least ``partial`` — the same
    gate the tracing arm applies before ``_snapshot_chain``), or the
    stub holds no pinnable chunk at all (:class:`_NoPinnableChunk` —
    title-page / reference-list only). Also ``None`` on a transient
    verify error after a paid-for ``no`` — that case flags
    ``ev.frontier["verify_retry"]`` so the caller retries next pass
    instead of recording a rejection. Only a true rejection lands in
    ``meta.rejected_stubs`` and is not re-verified every pass."""
    from precis.store.types import Tag

    claim_text = _claim_body(conn, finding.ref_id)
    try:
        candidates = _grounding_candidates(
            store, embedder, claim_text, stub_ref_id, chunks
        )
    except _NoPinnableChunk:
        ev.reason = "no_pinnable_chunk"
        ev.frontier = {"ref_id": stub_ref_id, "rejected": "no_pinnable_chunk"}
        return None

    chunk_id, chunk_ord = candidates[0][:2]
    ev.frontier = {"ref_id": stub_ref_id, "ord": chunk_ord, "chunk_id": chunk_id}
    verification: dict[str, Any] | None = None
    if with_llm:
        # STANCE gate: a stub whose chunk does NOT support the claim
        # (verdict "no") must not ground it — the same "at least partial"
        # rule the tracing arm applies before establishing. But the gate
        # judges a *chunk*, and the pick is a top-1 heuristic: a "no"
        # rejects that candidate, not the stub — the next candidates are
        # verified in turn and the stub is shelved only when every
        # shortlisted chunk fails (gr517168). A failed/absent verdict
        # grounds the candidate anyway — the pre-shortlist semantics —
        # but NOT once a paid-for "no" is on the table: then a transient
        # error stops the loop without grounding and without rejecting,
        # so the next pass retries instead of minting an unverified pin
        # over negative evidence.
        target = _fetch_ref(conn, stub_ref_id)
        accepted = False
        attempts = 0
        saw_no = False
        for cand_id, cand_ord, cand_text in candidates:
            verification = None
            chunk_id, chunk_ord = cand_id, cand_ord
            ev.frontier["ord"] = cand_ord
            ev.frontier["chunk_id"] = cand_id
            verdict = _verify_support_with_caveats(
                claim=claim_text,
                scope=finding.meta.get("scope") or {},
                target_cite_key=(target or {}).get("slug") or f"ref:{stub_ref_id}",
                target_chunk_ord=cand_ord,
                target_chunk_text=cand_text,
            )
            if verdict:
                attempts += 1
                ev.llm = {
                    "hook": "verify",
                    "supports": verdict.get("supports"),
                    "caveats_n": len(verdict.get("caveats") or []),
                    "cited_others_n": len(verdict.get("cited_others") or []),
                    "attempts": attempts,
                }
                if str(verdict.get("supports") or "") not in ("yes", "partial"):
                    saw_no = True
                    continue
                verification = verdict
            elif saw_no:
                ev.frontier["verify_retry"] = True
                ev.reason = "verify_retry"
                return None
            accepted = True
            break
        if not accepted:
            # Every shortlisted chunk drew a stance "no" — the stub is
            # rejected; other linked stubs may still ground.
            ev.frontier["rejected"] = "stance_no"
            ev.reason = "stub_rejected"
            return None

    hop: dict[str, Any] = {
        "ref_id": stub_ref_id,
        "chunk_id": chunk_id,
        "ord": chunk_ord,
    }
    if verification:
        hop["verification"] = verification

    store.add_link(
        src_ref_id=finding.ref_id,
        dst_ref_id=stub_ref_id,
        dst_pos=chunk_ord,
        relation=_DERIVED_FROM,
        conn=conn,
    )
    store.update_ref(finding.ref_id, meta_patch={"chain": [hop]}, conn=conn)
    store.add_tag(
        finding.ref_id,
        Tag.closed(_STATUS_NAMESPACE, _TRACING),
        set_by="chase",
        replace_prefix=True,
        conn=conn,
    )
    _clear_dead_reason(conn, finding.ref_id)
    ev.next = {"ref_id": stub_ref_id, "chunk_id": chunk_id, "ord": chunk_ord}
    ev.reason = "grounded"
    return "advanced", ev


def _advance_acquiring(
    conn: Connection,
    store: Store,
    finding: FindingRow,
    ev: _Event,
    *,
    with_llm: bool,
    embedder: Any,
) -> tuple[str, _Event]:
    """Advance an ``acquiring`` finding by at most one step.

    Polls the finding's linked ``awaits-evidence`` stubs (see
    :func:`~precis.handlers._finding_acquire.put_acquiring`).
    The FIRST stub found with body chunks gets grounded (see
    :func:`_ground_on_stub`) — ``"advanced"``, flips to ``tracing``.
    While every stub is still bare, this is a no-op ``"waiting"`` pass
    UNLESS every stub is fetch-exhausted (:func:`_stub_exhausted`) past
    the acquisition-mode grace window (:func:`_acquire_grace_days`), in
    which case it's an honest ``dead_chain(reason=unacquirable)`` give-up
    (the acquisition-mode give-up rule) — never the tracing arm's
    empty-chain instant-dead (an acquiring finding is MINTED with an
    empty ``meta.chain`` by design). The give-up also files a
    'Fetch by hand: …' ``want-paper`` todo on the owner's queue for the
    still-unacquired stubs (see :func:`_file_want_paper_todo`, gr635726).
    """
    stub_links = store.links_for(
        finding.ref_id, direction="out", relation=_AWAITS_EVIDENCE
    )
    if not stub_links:
        # put(kind='finding', wants=...) always links >=1 stub -- an
        # acquiring finding with none is an upstream anomaly, not a
        # legitimate "still waiting" state. Defensive dead, not an
        # infinite wait on nothing to poll.
        _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason="no_stubs")
        ev.reason = "no_stubs"
        return "dead", ev

    all_exhausted = True
    hand_fetch: list[tuple[int, str]] = []
    for stub_link in stub_links:
        stub_ref_id = stub_link.dst_ref_id
        if stub_ref_id in set(finding.meta.get("rejected_stubs") or []):
            continue  # stance-"no" / unpinnable verdict already paid for
        stub = _fetch_ref(conn, stub_ref_id)
        if stub is None:
            continue  # soft-deleted stub -- neither blocks nor grounds
        chunks = _fetch_chunks(conn, stub_ref_id)
        if chunks:
            out = _ground_on_stub(
                conn,
                store,
                finding,
                ev,
                stub_ref_id=stub_ref_id,
                chunks=chunks,
                with_llm=with_llm,
                embedder=embedder,
            )
            if out is not None:
                return out
            if ev.frontier.get("verify_retry"):
                # A paid-for "no" then a transient verify failure — not a
                # rejection: the stub retries next pass and does not
                # count toward the give-up check.
                all_exhausted = False
                continue
            # Stub rejected (stance "no", or nothing pinnable) — record it
            # so a later pass doesn't re-verify the same paid call. A
            # rejected stub counts as exhausted for the give-up check.
            rejected = list(finding.meta.get("rejected_stubs") or [])
            if stub_ref_id not in rejected:
                rejected.append(stub_ref_id)
                store.update_ref(
                    finding.ref_id,
                    meta_patch={"rejected_stubs": rejected},
                    conn=conn,
                )
            continue
        if not _stub_exhausted(conn, stub_ref_id):
            all_exhausted = False
        else:
            # Live, chunk-less, fetch-exhausted: the human is the only
            # remaining fetcher — name it in the want-paper ask.
            hand_fetch.append((stub_ref_id, _stub_label(stub)))

    if all_exhausted:
        waits, run_age_days = _waiting_run_stats(conn, finding.ref_id)
        grace_days = _acquire_grace_days()
        if run_age_days >= grace_days:
            _set_status(conn, finding.ref_id, _DEAD_CHAIN, reason=_UNACQUIRABLE)
            if hand_fetch:
                _file_want_paper_todo(conn, store, finding, hand_fetch)
            ev.reason = _UNACQUIRABLE
            ev.frontier["waited_days"] = round(run_age_days, 1)
            ev.frontier["waits"] = waits
            return "dead", ev

    return "waiting", ev


# ── Runner ─────────────────────────────────────────────────────────


def run_finding_chase_pass(
    store: Store,
    *,
    limit: int = 32,
    with_llm: bool | None = None,
    taproot_enabled: bool | None = None,
    taproot_embedder: Any = None,
) -> dict[str, int]:
    """Process up to ``limit`` ``STATUS:tracing`` findings.

    Each finding runs in its own transaction so a single failure
    doesn't poison the batch. ``with_llm`` defaults to the
    ``PRECIS_CHASE_LLM`` env (truthy values turn the LLM hooks on).

    ``taproot_enabled`` (Phase-3 W1 forward bridge) defaults to the
    ``PRECIS_TAPROOT_CHASE_ENABLED`` env — independent of
    ``PRECIS_CHASE_LLM``/``with_llm``; it only has any effect on a
    finding whose pass *also* ran with the LLM verifier (see
    :func:`advance_finding`). ``taproot_embedder`` is threaded to
    :func:`_taproot_bridge` for ``canon.block``'s ANN lookup — the caller
    (``cli/worker.py``) constructs it once per boot; ``None`` degrades
    the bridge to a no-op rather than erroring.

    Returns a dict suitable for ``BatchResult`` aggregation:
    ``{claimed, ok, failed}``. The expanded counts
    (advanced/terminated/dead/...) are visible in DEBUG logs.
    """
    if with_llm is None:
        with_llm = bool(int(os.environ.get("PRECIS_CHASE_LLM", "0") or "0"))
    if taproot_enabled is None:
        taproot_enabled = bool(int(os.environ.get(_TAPROOT_CHASE_ENV, "0") or "0"))

    # gr658507: close ``want-paper`` asks whose paper has landed and
    # revive their ``dead_chain(unacquirable)`` findings. That status is
    # terminal to the claim query, so without this sweep nothing ever
    # notices the evidence arrived — the ask just rots on the owner's
    # queue. Runs before the drain check: queue housekeeping, not new
    # claim work (a revived finding simply waits out the drain as
    # ``acquiring``).
    try:
        asks_closed = _sweep_want_paper_asks(store)
    except Exception:  # pragma: no cover — defensive
        log.warning("chase: want-paper sweep failed", exc_info=True)
        asks_closed = 0
    if asks_closed:
        log.info("chase: closed %d satisfied want-paper ask(s)", asks_closed)

    if drain_requested():
        # A draining worker takes no new findings (gr575071): the pass's
        # LLM verdicts route through the same drain-refused slot arm, so
        # claiming is a tight claim→refuse loop for the whole drain window.
        return {"claimed": 0, "ok": 0, "failed": 0}

    # Stage 1: claim under a short-lived tx.
    with store.pool.connection() as conn:
        findings = claim_tracing_findings(conn, limit=limit)
        # The SKIP LOCKED claim holds row locks until commit; we want
        # the rows but not the locks (we'll touch each in its own tx).
        # The cleanest release is committing the (empty-write)
        # transaction here.

    result = PassResult(claimed=len(findings))
    for finding in findings:
        if drain_requested():
            # Drain flipped mid-pass: the SKIP LOCKED "claim" was released
            # at commit, so the un-walked findings simply stay ``tracing``
            # for the next generation — never a dispatch the router's
            # drain arm would refuse.
            break
        t0 = time.perf_counter()
        try:
            with store.pool.connection() as conn:
                outcome, ev = advance_finding(
                    conn,
                    store,
                    finding,
                    with_llm=with_llm,
                    taproot_enabled=taproot_enabled,
                    taproot_embedder=taproot_embedder,
                )
                duration_ms = int((time.perf_counter() - t0) * 1000)
                _flush_event(store, conn, finding.ref_id, outcome, ev, duration_ms)
                conn.commit()
            field = _OUTCOME_FIELD[outcome]
            setattr(result, field, getattr(result, field) + 1)
        except Exception as exc:  # pragma: no cover — defensive
            duration_ms = int((time.perf_counter() - t0) * 1000)
            log.warning(
                "chase: ref_id=%s failed: %s", finding.ref_id, exc, exc_info=True
            )
            try:
                ev = _Event(decision="failed", error=str(exc)[:400])
                store.append_event(
                    finding.ref_id,
                    source=_SOURCE,
                    event="failed",
                    payload=_event_payload(ev),
                    duration_ms=duration_ms,
                )
            except Exception:  # pragma: no cover — event log itself failed
                log.warning("chase: failed to record failure event", exc_info=True)
            result.failed += 1

    ok = (
        result.advanced
        + result.terminated
        + result.dead
        + result.multi
        + result.cycled
        + result.waiting
    )
    log.debug(
        "chase: claimed=%d advanced=%d terminated=%d dead=%d "
        "multi=%d cycled=%d waiting=%d failed=%d",
        result.claimed,
        result.advanced,
        result.terminated,
        result.dead,
        result.multi,
        result.cycled,
        result.waiting,
        result.failed,
    )
    return {"claimed": result.claimed, "ok": ok, "failed": result.failed}


_OUTCOME_FIELD = {
    "advanced": "advanced",
    "terminated": "terminated",
    "dead": "dead",
    "multi": "multi",
    "cycle": "cycled",
    "waiting": "waiting",
}


# ── Event flush ────────────────────────────────────────────────────


def _event_payload(ev: _Event) -> dict[str, Any]:
    """Project an _Event into the JSONB payload shape.

    Strips empty / None fields so the row stays compact. The
    ``decision`` field rides in the ``event`` column on the
    ref_events row, not the payload, so it's omitted here.
    """
    out: dict[str, Any] = {}
    if ev.frontier:
        out["frontier"] = ev.frontier
    if ev.next is not None:
        out["next"] = ev.next
    if ev.reason is not None:
        out["reason"] = ev.reason
    if ev.inline_cites_detected:
        out["inline_cites_detected"] = ev.inline_cites_detected
    if ev.llm is not None:
        out["llm"] = ev.llm
    if ev.error is not None:
        out["error"] = ev.error
    return out


def _flush_event(
    store: Store,
    conn: Connection,
    ref_id: int,
    outcome: str,
    ev: _Event,
    duration_ms: int,
) -> None:
    """Write one ref_events row for the just-completed chase pass.

    Participates in the same transaction as the chase mutations so
    a single COMMIT writes both atomically.
    """
    store.append_event(
        ref_id,
        source=_SOURCE,
        event=outcome,
        payload=_event_payload(ev),
        duration_ms=duration_ms,
        cost_usd=ev.cost_usd,
        conn=conn,
    )


# ── Internals ──────────────────────────────────────────────────────


def _fetch_ref(conn: Connection, ref_id: int) -> dict[str, Any] | None:
    """Minimal ref-row fetch (id, slug, kind, deleted, identifiers JSONB)."""
    row = conn.execute(
        """
        SELECT r.ref_id,
               -- >1 cite_key is legal (PK is (id_kind,id_value), not
               -- (ref_id,id_kind)); pick the canonical first-minted one
               -- (gr763051).
               (SELECT id_value FROM ref_identifiers
                 WHERE ref_id = r.ref_id AND id_kind = 'cite_key'
                 ORDER BY created_at, id_value LIMIT 1) AS slug,
               r.retired_at,
               COALESCE(
                 (SELECT jsonb_object_agg(id_kind, id_value)
                    FROM ref_identifiers WHERE ref_id = r.ref_id),
                 '{}'::jsonb
               ) AS identifiers,
               r.kind
          FROM refs r
         WHERE r.ref_id = %s
        """,
        (ref_id,),
    ).fetchone()
    if row is None or row[2] is not None:
        return None
    return {
        "ref_id": int(row[0]),
        "slug": row[1],
        "identifiers": dict(row[3] or {}),
        "kind": row[4],
    }


def _fetch_chunks(conn: Connection, ref_id: int) -> list[tuple[int, int, str]]:
    """Body chunks (ord >= 0) for ``ref_id``: list of ``(chunk_id, ord, text)``."""
    rows = conn.execute(
        "SELECT chunk_id, ord, text FROM chunks "
        "WHERE ref_id = %s AND ord >= 0 ORDER BY ord",
        (ref_id,),
    ).fetchall()
    return [(int(r[0]), int(r[1]), str(r[2])) for r in rows]


def _pinned_derived_chunks(
    conn: Connection, finding_ref_id: int, frontier_ref_id: int
) -> set[int]:
    """Chunk ids inside ``frontier_ref_id`` the finding itself pins via a
    ``derived-from`` edge carrying ``dst_chunk_id`` — the mint's own
    grounding assertion (``put(cited_in='slug~N')`` resolves ``dst_pos``
    to ``dst_chunk_id``; a reader minting a finding on its own source
    paper links the specific chunk the same way). Paper-level
    ``derived-from`` edges (``dst_chunk_id IS NULL`` — the plain
    ``cited_in='slug'`` mint and chase's own hop appends) carry no such
    assertion and are not returned.
    """
    rows = conn.execute(
        "SELECT dst_chunk_id FROM links "
        "WHERE src_ref_id = %s AND dst_ref_id = %s "
        "AND dst_chunk_id IS NOT NULL AND relation = %s",
        (finding_ref_id, frontier_ref_id, _DERIVED_FROM),
    ).fetchall()
    return {int(r[0]) for r in rows}


@trust_door("generated")
def _reground_derived_link(
    conn: Connection, finding_ref_id: int, frontier_ref_id: int, chunk_id: int
) -> None:
    """Ground the finding's paper-level ``derived-from`` edge to the
    frontier at ``chunk_id``, a passage the chase verified as supporting
    (gr650381). Callers gate on the verdict: a stance ``no`` never pins.

    Insert-only: a chunk-level row is added beside the paper-level one
    (``dst_chunk_id IS NULL``), copying its ``set_by`` and meta; the
    paper-level row is kept. Nothing happens when there is no paper-level
    row, when the chunk is not a live chunk of the frontier, or when the
    chunk-level row already exists, so a second call is a no-op.

    A machine-written edge needs a trust context, hence the ``generated``
    door (the chunk was picked by the LLM verifier).
    """
    conn.execute(
        "INSERT INTO links "
        "  (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation, "
        "   set_by, meta) "
        "SELECT l.src_ref_id, NULL, l.dst_ref_id, k.chunk_id, l.relation, "
        "       l.set_by, l.meta "
        "  FROM links l "
        "  JOIN chunks k ON k.chunk_id = %s AND k.ref_id = l.dst_ref_id "
        "   AND k.retired_at IS NULL "
        " WHERE l.src_ref_id = %s AND l.src_chunk_id IS NULL "
        "   AND l.dst_ref_id = %s AND l.dst_chunk_id IS NULL "
        "   AND l.relation = %s "
        "ON CONFLICT "
        "  (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation) "
        "DO NOTHING",
        (chunk_id, finding_ref_id, frontier_ref_id, _DERIVED_FROM),
    )


def _waiting_run_stats(conn: Connection, ref_id: int) -> tuple[int, float]:
    """Stats for the *current* consecutive-``waiting`` run of a finding.

    Returns ``(waits, age_days)`` where ``waits`` is the number of
    ``waiting`` chase events since the last non-waiting outcome (the
    same run the claim's exponential backoff counts) and ``age_days``
    is the wall-clock age, in days, of the *oldest* ``waiting`` event in
    that run. A finding with no prior ``waiting`` events returns
    ``(0, 0.0)``. Age — not count — is what gates the terminal give-up
    so a short, dense spin-loop burst can't trip it (see
    :data:`WAITING_ABANDON_AFTER_DAYS`).
    """
    row = conn.execute(
        """
        WITH boundary AS (
            SELECT COALESCE(
                (SELECT max(ts) FROM ref_events
                  WHERE ref_id = %(rid)s AND source = %(src)s
                    AND event <> 'waiting'),
                '-infinity'::timestamptz
            ) AS since
        )
        SELECT count(*)::int AS waits,
               COALESCE(
                   EXTRACT(EPOCH FROM (now() - min(e.ts))) / 86400.0,
                   0.0
               ) AS age_days
          FROM ref_events e, boundary b
         WHERE e.ref_id = %(rid)s AND e.source = %(src)s
           AND e.event = 'waiting' AND e.ts > b.since
        """,
        {"rid": ref_id, "src": _SOURCE},
    ).fetchone()
    if row is None:
        return 0, 0.0
    return int(row[0] or 0), float(row[1] or 0.0)


def _claim_body(conn: Connection, ref_id: int) -> str:
    """Read the finding_body chunk text for ``ref_id``."""
    row = conn.execute(
        "SELECT text FROM chunks "
        "WHERE ref_id = %s AND chunk_kind = 'finding_body' "
        "ORDER BY ord LIMIT 1",
        (ref_id,),
    ).fetchone()
    return str(row[0]) if row is not None else ""


def _pinnable_chunks(
    chunks: list[tuple[int, int, str]],
) -> list[tuple[int, int, str]]:
    """The pool a chain may pin on — chunks that carry grounding prose.

    A reference-list run or a title/author front-matter block says "this
    paper exists", never "this passage supports the claim" — pinning
    either mints a vacuous edge. The two read-only predicates are the
    same ones the taproot backfill / term-coverage sweeps use:
    :func:`precis.taproot.grounding.has_grounding_prose` (prose, not
    ord — an abstract grounds fine, a numeric table grounds a numeric
    claim) and :func:`precis.nanopub.term_coverage.is_bib_text` (a
    bibliography item or a run of them the reader did not tag
    ``references``)."""
    from precis.nanopub.term_coverage import is_bib_text
    from precis.taproot.grounding import has_grounding_prose

    return [c for c in chunks if has_grounding_prose(c[2]) and not is_bib_text(c[2])]


def _select_target_chunk(
    chunks: list[tuple[int, int, str]],
    frontier_ord: int | None,
    finding: FindingRow,
    *,
    with_llm: bool,
    pinned: set[int] | None = None,
) -> tuple[int, int, str] | None:
    """Pick the chunk in the target paper to walk from.

    Deterministic: if ``frontier_ord`` is set, use it; otherwise
    take the chunk with the highest lexical overlap with the
    finding's title (simple unigram match; ANN would be better but
    requires embedder access from the worker — defer).

    ``pinned`` (chunk ids the finding's own ``derived-from`` edges
    carry into this ref — :func:`_pinned_derived_chunks`) outranks the
    lexical pick but not an explicit ``frontier_ord``: the mint's
    grounding assertion is exact evidence, while the overlap guess is
    a heuristic. Only chunks surviving the pinnable filter can match.

    With ``--with-llm``, the LLM verifier confirms the pick or
    proposes an alternate ord.

    Candidates are restricted to pinnable chunks
    (:func:`_pinnable_chunks`): a pinned frontier ord that lands on a
    title page or reference list is refused and falls through to the
    lexical pick over the prose pool rather than pinning there.
    """
    chunks = _pinnable_chunks(chunks)
    if not chunks:
        return None
    if frontier_ord is not None:
        match = next((c for c in chunks if c[1] == frontier_ord), None)
        if match is not None:
            return match
        # Frontier ord was specified but no longer exists (re-ingest
        # renumbered the chunks). Fall through to lexical pick.
    if pinned:
        match = next((c for c in chunks if c[0] in pinned), None)
        if match is not None:
            return match

    title_tokens = _tokenize(finding.title)
    if not title_tokens:
        return chunks[0] if chunks else None

    best = max(chunks, key=lambda c: _overlap(title_tokens, _tokenize(c[2])))
    if with_llm:
        confirmed = _locate_chunk_in_target(
            claim=finding.title,
            proposed=best,
            alternates=[c for c in chunks if c[0] != best[0]][:3],
        )
        if confirmed is not None:
            return confirmed
    return best


def _tokenize(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"\w+", text) if len(w) > 2}


def _overlap(a: set[str], b: set[str]) -> int:
    return len(a & b)


def _detect_inline_cites(chunk_text: str) -> list[str]:
    """Extract inline citation tokens from a chunk.

    Returns the captured cite tokens (e.g. ``["[12]", "[5,7]"]``
    or ``["(Miller 2020)"]``). Empty list means no inline cites
    were detected → chunk is a candidate terminal.
    """
    hits: list[str] = []
    for m in _NUMBERED_RE.finditer(chunk_text):
        hits.append(m.group(0))
    for m in _AUTHOR_YEAR_RE.finditer(chunk_text):
        hits.append(m.group(0))
    return hits


@dataclass(frozen=True)
class _NextHopTarget:
    """Resolved next-hop reference (doi / arxiv / s2 / cite_key plus title)."""

    doi: str | None
    arxiv: str | None
    s2_id: str | None
    title: str
    year: int | None
    #: Mint-time S2 metadata patch (see :func:`~precis.ingest.
    #: semantic_scholar.s2_stub_meta`) — set only when the source S2 ref
    #: dict carried abstract/fields/citation_count beyond the bare
    #: doi/arxiv/s2_id/title/year narrowed above; merged into a freshly
    #: minted stub's ``refs.meta`` by :func:`_resolve_or_create_stub`.
    s2_meta: dict[str, Any] | None = None


@dataclass(frozen=True)
class _MultiCandidate:
    """Sentinel returned when >1 reference plausibly matches."""

    candidates: list[_NextHopTarget]


def _pick_next_hop(
    *,
    inline_cites: list[str],
    s2_references: list[dict[str, Any]] | None,
    with_llm: bool,
    chunk_text: str,
) -> _NextHopTarget | _MultiCandidate | None:
    """Resolve inline cites to the single next-hop reference.

    Numbered bracket form ``[12]`` indexes into ``s2_references``
    (1-based — S2's order matches the bibliography order).
    Author-year form fuzzy-matches against ``s2_references[*].title``
    / ``year`` (cheap substring match; defer better matching).

    Multi-candidate: return :class:`_MultiCandidate` so the caller
    can tag the finding and stop. With ``with_llm``, an LLM
    disambiguation pass can collapse it to a single pick.
    """
    if not inline_cites or not s2_references:
        return None

    # Aggregate all numbered refs cited in the chunk.
    candidates: list[_NextHopTarget] = []
    seen: set[int] = set()
    for token in inline_cites:
        nums = _NUMBERED_RE.findall(token)
        for grp in nums:
            for n_str in grp.split(","):
                n = int(n_str.strip())
                if n in seen or n < 1 or n > len(s2_references):
                    continue
                seen.add(n)
                ref = s2_references[n - 1]
                candidates.append(_ref_to_target(ref))

    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    if with_llm:
        pick = _disambiguate_candidates(chunk_text, candidates)
        if pick is not None and 0 <= pick < len(candidates):
            return candidates[pick]

    return _MultiCandidate(candidates=candidates)


def _ref_to_target(s2_ref: dict[str, Any]) -> _NextHopTarget:
    # ``s2_ref`` is a ``_load_s2_references`` entry — usually the narrow
    # doi/s2_id/title/year shape from ``ingest.citations._get_references``,
    # but build the mint-time S2 patch whenever it happens to carry more
    # (abstract/fields/citation_count) rather than assuming it never does.
    from precis.ingest.semantic_scholar import s2_stub_meta_if_present

    s2_meta = s2_stub_meta_if_present(s2_ref, now=datetime.now(UTC))
    return _NextHopTarget(
        doi=(s2_ref.get("doi") or None) or None,
        arxiv=None,
        s2_id=(s2_ref.get("s2_id") or None) or None,
        title=str(s2_ref.get("title") or ""),
        year=s2_ref.get("year"),
        s2_meta=s2_meta,
    )


def _s2_paper_id(identifiers: dict[str, Any]) -> str | None:
    """Build an S2-queryable paper id from a ref's ``ref_identifiers`` dict."""
    if identifiers.get("doi"):
        return f"doi:{identifiers['doi']}"
    if identifiers.get("arxiv"):
        return f"arxiv:{identifiers['arxiv']}"
    if identifiers.get("s2"):
        return str(identifiers["s2"])
    return None


def load_s2_citation_graph(identifiers: dict[str, Any]) -> dict[str, Any] | None:
    """Fetch a paper's full S2 citation-graph result: ``references`` +
    ``cited_by`` in one call (:func:`precis.ingest.citations.citations`).

    Public (no leading underscore) because it's shared beyond this
    module: :func:`_load_s2_references` below uses the outbound half;
    ``workers/inbound_chase.py`` uses the ``cited_by`` half — previously
    fetched and silently discarded by :func:`_load_s2_references`. One S2
    call per paper now serves both directions instead of two.

    Returns ``None`` on S2 failure (rate-limit, network, no usable
    identifier) — callers treat this as "can't resolve" and retry next
    pass.
    """
    # Lazy import: ``semanticscholar`` ships in the ``[paper]`` extra, but
    # this module is on the ``get(kind='paper')`` read path (via
    # ``inbound_chase.mark_paper_active``), which must work in venvs
    # without that extra (asa's /opt/asa). Same pattern as
    # ``watch_poll.py`` / ``backfill/citation_recall.py``.
    from precis.ingest.citations import citations as fetch_s2_citations

    paper_id = _s2_paper_id(identifiers)
    if paper_id is None:
        return None
    try:
        return fetch_s2_citations(paper_id)
    except Exception as exc:  # pragma: no cover — defensive
        log.debug("chase: S2 lookup failed for %s: %s", paper_id, exc)
        return None


def _load_s2_references(identifiers: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Fetch the source paper's S2 references list (ordered).

    Returns ``None`` on S2 failure (rate-limit, network) — the chase
    treats this as "can't resolve" and leaves the finding tracing
    for the next pass.
    """
    result = load_s2_citation_graph(identifiers)
    if result is None:
        return None
    refs = result.get("references")
    return refs if isinstance(refs, list) else None


def _resolve_or_create_stub(
    conn: Connection, store: Store, target: _NextHopTarget
) -> int | None:
    """Resolve a next-hop target to a ref_id, creating a stub if needed.

    Returns ``None`` when the target has no usable external ID
    (caller will tag dead_chain). Otherwise returns the ref_id of
    the existing or freshly-minted ref.
    """
    # Probe existing refs by every identifier we have.
    from precis.identity import arxiv_doi_aliases, normalize_doi
    from precis.store._identifiers_ops import _normalise_identifier

    probes: list[tuple[str, str]] = []
    if target.doi:
        # Canonicalise (lowercase + strip doi:/URL prefixes) so the probe and
        # the minted stub row match the trigger-lowercased storage form.
        norm_doi = normalize_doi(target.doi)
        if norm_doi:
            probes.append(("doi", norm_doi))
    if target.arxiv:
        # Same normalisation ``insert_ref_identifiers`` applies (strip
        # arxiv:/version spelling, lowercase) or a mixed-case target
        # misses the stored row.
        norm_arxiv = _normalise_identifier("arxiv", target.arxiv)
        if norm_arxiv:
            probes.append(("arxiv", norm_arxiv))
    if target.s2_id:
        probes.append(("s2", target.s2_id))
    if not probes:
        return None  # No external ID → no stub (per design).

    # gr711568: ``arxiv:<id>`` and its DataCite DOI
    # ``10.48550/arxiv.<id>`` are one preprint — the probe sees the
    # derived alias of each, and the mint below registers both.
    direct_count = len(probes)
    probes.extend(arxiv_doi_aliases(probes))

    for i, (id_kind, id_value) in enumerate(probes):
        row = conn.execute(
            "SELECT ref_id FROM ref_identifiers WHERE id_kind = %s AND id_value = %s",
            (id_kind, id_value),
        ).fetchone()
        if row is not None:
            if i >= direct_count:
                # Derived-alias hit: fold the asked-for ids onto the
                # held row so the next pass probes it directly.
                for _k, _v in probes[:direct_count]:
                    conn.execute(
                        "INSERT INTO ref_identifiers "
                        "(id_kind, id_value, ref_id, source) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                        (_k, _v, int(row[0]), "chase"),
                    )
            return int(row[0])

    # No hit — mint a stub. The chase actor pins set_by='chase' so
    # the audit trail surfaces every chase-created ref.
    from precis.identity import _title_key_word, make_cite_key

    key_authors = [{"family": _title_key_word(target.title) or "anon"}]
    cite_key = make_cite_key(key_authors, target.year, taken=set())
    title = target.title or "(no title)"
    stub_meta: dict[str, Any] = {**(target.s2_meta or {}), "set_by": "chase"}
    try:
        # Savepoint: a refused insert (live slug conflict) rolls the
        # partial ``refs`` row back without killing the caller's
        # transaction — the same shape ``ensure_skill_ref`` uses.
        with conn.transaction():
            new_ref = store.insert_ref(
                kind="paper",
                slug=cite_key,
                title=title,
                meta=stub_meta,
                conn=conn,
            )
    except Conflict:
        # cite_key is a global namespace — a LIVE ref of some kind
        # holds the slug (gr517405; the Conflict's savepoint already
        # undid the orphan ``refs`` row). A same-kind holder that is
        # the same work gets adopted (the identifier probes missed, so
        # the verdict falls to DOI/arxiv/s2 on the holder row or a
        # gated title match, mirroring ``upsert_stub_paper``); a
        # different work — or a foreign-kind holder — mints under a
        # disambiguated slug. Either way the pass advances instead of
        # failing on the held slug (gr549326).
        holder = store.live_slug_owner(cite_key, conn=conn)
        if (
            holder is not None
            and holder.kind == "paper"
            and _held_slug_is_same_work(conn, holder, target, probes)
        ):
            # Same work: fold the candidate onto the held ref and
            # register any external ids it lacks, so the next pass's
            # probe hits it directly.
            for id_kind, id_value in probes:
                conn.execute(
                    "INSERT INTO ref_identifiers "
                    "(id_kind, id_value, ref_id, source) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (id_kind, id_value, holder.id, "chase"),
                )
            return int(holder.id)
        # Different work (or a foreign-kind holder): roll the cite_key
        # suffix past every taken key with this base — alias rows count
        # too (gr521515), same as ``upsert_stub_paper``'s mint.
        taken_rows = conn.execute(
            "SELECT id_value FROM ref_identifiers "
            "WHERE id_kind IN ('cite_key', 'cite_key_alias') "
            "AND id_value LIKE %s",
            (cite_key + "%",),
        ).fetchall()
        cite_key = make_cite_key(
            key_authors, target.year, taken={str(r[0]) for r in taken_rows}
        )
        with conn.transaction():
            new_ref = store.insert_ref(
                kind="paper",
                slug=cite_key,
                title=title,
                meta=stub_meta,
                conn=conn,
            )
    # Register every external ID we have, plus the chase-actor row —
    # the caller's pairs only; the derived cross-scheme spellings are a
    # probe/fold device, not rows of their own (gr711568).
    for id_kind, id_value in probes[:direct_count]:
        conn.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (id_kind, id_value, new_ref.id, "chase"),
        )
    return int(new_ref.id)


def _held_slug_is_same_work(
    conn: Connection,
    holder: Any,
    target: _NextHopTarget,
    probes: list[tuple[str, str]],
) -> bool:
    """Whether the live ``paper`` holding a mint-collided slug is the same
    work as the next-hop target (gr549326).

    Identifier legs decide first: an id shared with the target is a
    same-work match (reaches here only when the global probe missed,
    e.g. a holder row written under a denormalised spelling — values are
    compared normalised); an id of the SAME kind but a different value
    vetoes. Without the veto a corrigendum or companion paper with a
    near-identical title would fold onto the original and take the
    second work's DOI stamped on it. Only when the holder carries none
    of the target's identifier kinds does a gated title match decide —
    pg_trgm ``similarity`` >= 0.85 on the plain title views plus
    ``title_merge_refusal`` (>=5 content tokens or the identical-title
    waiver, years within 1, agreeing bylines).
    """
    from precis.identity import normalize_arxiv, normalize_doi
    from precis.utils.title_merge import title_merge_refusal
    from precis.utils.title_views import title_plain

    def _norm_id(id_kind: str, id_value: str) -> str:
        if id_kind == "doi":
            return normalize_doi(id_value) or id_value
        if id_kind == "arxiv":
            return normalize_arxiv(id_value) or id_value
        return id_value

    held_by_kind: dict[str, set[str]] = {}
    for k, v in conn.execute(
        "SELECT id_kind, id_value FROM ref_identifiers WHERE ref_id = %s",
        (int(holder.id),),
    ).fetchall():
        held_by_kind.setdefault(str(k), set()).add(str(v))
    for id_kind, id_value in probes:
        held_norm = {_norm_id(id_kind, v) for v in held_by_kind.get(id_kind, ())}
        if _norm_id(id_kind, id_value) in held_norm:
            return True
        if held_norm:
            return False  # same id kind, different value → different work

    if not (target.title or "").strip() or not (holder.title or "").strip():
        return False
    row = conn.execute(
        "SELECT similarity(%s, %s)",
        (title_plain(target.title), title_plain(holder.title)),
    ).fetchone()
    sim = float(row[0]) if row and row[0] is not None else 0.0
    if sim < 0.85:
        return False
    return (
        title_merge_refusal(
            target.title,
            target.year,
            None,
            holder.title,
            holder.year,
            holder.authors,
            sim=sim,
            unknown_year_min_sim=0.95,
        )
        is None
    )


def _record_candidates(
    conn: Connection,
    store: Store,
    finding_ref_id: int,
    candidates: list[_NextHopTarget],
) -> None:
    """Persist multi-candidate refs as `derived-from candidate=true` links.

    The user resolves by calling ``edit(kind='finding', id=N,
    pick_candidate='<cite_key>')`` (deferred verb — for now the
    candidates surface via ``get(kind='finding')`` rendering).
    """
    for cand in candidates:
        ref_id = _resolve_or_create_stub(conn, store, cand)
        if ref_id is None:
            continue
        store.add_link(
            src_ref_id=finding_ref_id,
            dst_ref_id=ref_id,
            dst_pos=None,
            relation=_DERIVED_FROM,
            meta={"candidate": True},
            conn=conn,
        )


def _aggregate_caveats(chain: list[dict[str, Any]]) -> list[str]:
    """Caveats from every hop's ``verification.caveats``, deduped,
    order-preserved. Shared by :func:`_snapshot_chain` (``meta.caveats``)
    and :func:`_taproot_bridge` (the evidence-edge ``meta.caveats``), so
    the two stay in lockstep rather than drifting apart."""
    aggregated: list[str] = []
    seen: set[str] = set()
    for hop in chain:
        v = hop.get("verification") or {}
        for c in v.get("caveats") or []:
            c_str = str(c).strip()
            if c_str and c_str not in seen:
                seen.add(c_str)
                aggregated.append(c_str)
    return aggregated


def _evidence_edge_meta(
    verification: dict[str, Any] | None,
    chain: list[dict[str, Any]],
    *,
    slug: str,
    ord_: int | None,
    claim_sentence: str,
) -> dict[str, Any]:
    """Map one hop's ``verification`` dict to a taproot evidence edge's
    ``meta`` shape. Shared by :func:`_taproot_bridge`'s terminal write
    (W1) and its intermediate-hop corroborator attach (W2), so the two
    stay in lockstep rather than drifting apart.

    ``caveats`` is always the whole-chain aggregate (:func:`_aggregate_caveats`)
    -- the same value on every edge for a given chain -- while
    ``source_handle`` is per-hop (``slug``/``ord_`` are the attaching
    hop's own, not the terminal's). ``verification=None`` (a hop that was
    never LLM-verified, e.g. an untouched intermediate frontier) yields a
    minimal meta with ``support``/``support_reason`` left ``None`` rather
    than fabricating a verdict.

    A real ``verification`` additionally stamps
    ``verified_by='chase-verify'`` / ``verified_at`` /
    ``verified_claim_sha`` (of ``claim_sentence`` — the finding's title,
    the user-asserted claim the bridge mints; the verifier read the
    finding's body wording of that same claim) so the ``support`` it
    carries is a fingerprinted verdict, never a bare mint-time stamp. On
    an ``attach`` onto a differently-worded existing hub the sha won't
    match that hub's live title, and the publish preflight reads the edge
    as unverified there — honest, since the verifier never saw that
    wording.
    """
    v = verification or {}
    meta: dict[str, Any] = {
        "support": v.get("supports"),
        "support_reason": v.get("support_reason"),
        "caveats": _aggregate_caveats(chain),
        "char_offset": None,  # no producer yet (deferred)
        "source_handle": f"{slug}~{ord_}" if ord_ is not None else slug,
    }
    if verification is not None:
        meta.update(
            {
                "verified_by": "chase-verify",
                "verified_at": datetime.now(UTC).isoformat(),
                "verified_claim_sha": claim_sha(claim_sentence),
            }
        )
    return meta


# caveats aggregated from the hops' LLM verification verdicts
@trust_door("generated")
def _snapshot_chain(
    conn: Connection, store: Store, finding_ref_id: int, chain: list[dict[str, Any]]
) -> None:
    """Run the chain-snapshot pass at chain termination.

    Per finding-chase.md §"Chain-snapshot pass":
    1. ``meta.primary_cite_key`` = cite_key of the last chain entry.
    2. ``meta.via_cite_keys`` = ordered cite_keys of intermediate
       entries (excluding the finding's initial cite AND the primary).
    3. ``meta.caveats`` = aggregated caveats from every hop's
       ``verification.caveats`` (deduped, order-preserved).
    4. Re-emit ``card_combined`` via DELETE+INSERT.
    5. Flip ``STATUS:tracing`` → ``STATUS:established``.

    No LLM call here — pure text concat + DB writes.
    """
    cite_keys: list[str] = []
    for hop in chain:
        ref = _fetch_ref(conn, int(hop["ref_id"]))
        slug = ref["slug"] if ref else None
        cite_keys.append(slug or f"ref:{hop['ref_id']}")

    primary_cite_key = cite_keys[-1] if cite_keys else None
    # via = intermediate hops, excluding the initial cite (first)
    # AND the primary (last). For a 2-hop chain (initial → primary)
    # this is empty.
    via_cite_keys = cite_keys[1:-1] if len(cite_keys) > 2 else []

    aggregated_caveats = _aggregate_caveats(chain)

    # Patch the finding's meta.
    store.update_ref(
        finding_ref_id,
        meta_patch={
            "chain": chain,
            "primary_cite_key": primary_cite_key,
            "via_cite_keys": via_cite_keys,
            "caveats": aggregated_caveats,
        },
        conn=conn,
    )

    # Re-emit card_combined. DELETE the old row so the embedding row
    # cascades away → next embed pass will re-embed the new card.
    conn.execute(
        "DELETE FROM chunks WHERE ref_id = %s AND ord = -1",
        (finding_ref_id,),
    )
    # Pull the finding title for the card text.
    title_row = conn.execute(
        "SELECT title FROM refs WHERE ref_id = %s", (finding_ref_id,)
    ).fetchone()
    title = title_row[0] if title_row else ""
    via_str = ",".join(via_cite_keys)
    card_text = (
        f"{title} [primary={primary_cite_key}; via={via_str}]"
        if via_cite_keys
        else f"{title} [primary={primary_cite_key}]"
    )
    conn.execute(
        "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
        "VALUES (%s, %s, %s, %s, %s::jsonb)",
        (finding_ref_id, -1, "card_combined", card_text, "{}"),
    )

    # Flip the status tag.
    from precis.store.types import Tag

    store.add_tag(
        finding_ref_id,
        Tag.closed(_STATUS_NAMESPACE, _ESTABLISHED),
        set_by="chase",
        replace_prefix=True,
        conn=conn,
    )
    # An established finding carries no death marker — a finding that
    # was dead_chained once and re-advanced (a concurrent claim taken
    # before the dead commit) keeps the stale meta.dead_reason
    # otherwise (gr510556).
    _clear_dead_reason(conn, finding_ref_id)


def _taproot_bridge(
    conn: Connection,
    store: Store,
    finding: FindingRow,
    *,
    chain: list[dict[str, Any]],
    verification: dict[str, Any],
    target: dict[str, Any],
    chunk_ord: int,
    embedder: Any,
) -> None:
    """Phase-3 W1 forward bridge: mint/attach a taproot claim hub for a
    finding that just established, off the terminal hop's LLM verdict.

    Called from :func:`advance_finding` right after :func:`_snapshot_chain`,
    on the SAME ``conn`` — so the hub/edge write lands in the same
    transaction as the ``STATUS:established`` flip. The
    ``block``/``judge_candidate``/``place`` → :func:`~precis.taproot.hub.apply_placement`
    write is wrapped in a nested transaction (savepoint): a taproot failure
    (bad embedder, dispatch error, a genuine bug) rolls back only the
    taproot write, never the surrounding established-flip -- the chase's
    deterministic outcome must never depend on taproot's health.

    Exception: a ``needs_review`` :class:`~precis.taproot.canon.Placement`
    files a ``kind='todo'`` via ``_todo_fn`` -> :func:`_file_taproot_review_todo`,
    which deliberately does NOT ride ``conn``/this savepoint -- it opens
    and commits its own ``store.tx()``. Filing the review todo is a
    side-effect for a human, not part of the atomic evidence write (there
    is no hub/edge write to keep in lockstep with on a ``needs_review``
    placement in the first place), so it stands on its own regardless of
    what else this savepoint or the outer established-flip transaction
    does.

    Skips (no hub, no edge, no LLM canon calls) on:
    * no embedder available (``block`` needs ``.embed_one`` — degrade
      gracefully rather than crash the chase);
    * ``verification["supports"] == "no"`` (NO-SUPPORT: never record a
      non-supporting paper as evidence);
    * an empty finding title (the NO-CLAIM equivalent here — see the
      module-level note on why this doesn't call
      :func:`~precis.taproot.canon.extract_claim`).

    **Decomposition deferral** (docs/backlog/taproot-atomic-claims.md): this
    bridge never calls :func:`~precis.taproot.canon.extract_claim`, so it
    never sees a :class:`~precis.taproot.canon.ClaimExtraction` and never
    decomposes — it still builds one flat ``CanonicalClaim`` from
    ``finding.title`` and routes it through the single-claim
    ``block``/``judge_candidate``/``place`` → :func:`~precis.taproot.hub.apply_placement`
    path. In ``embedding`` mode, candidates beyond
    :data:`~precis.taproot.canon.DEDUP_MAX_DISTANCE` receive a
    ``judge="embedding"`` verdict without an LLM call.
    A chase-minted hub can still be a composite (bundling multiple
    conjuncts) until a human migration pass
    revisits it; :func:`precis.taproot.backfill.apply_chunk` is the only
    caller currently wired to the decomposition-aware
    :func:`~precis.taproot.hub.apply_extraction` write door. Deliberate scope
    limit, not an oversight — see the design doc's "Migration of existing
    hubs" section.
    """
    if embedder is None:
        log.info(
            "taproot: bridge skipped for finding ref_id=%s (no embedder)",
            finding.ref_id,
        )
        return

    supports = verification.get("supports")
    if supports == "no":
        return

    # The finding's own title *is* the claim -- chase findings are
    # already user-asserted claims being traced to a source, unlike a raw
    # paper chunk that may or may not assert anything. So this builds the
    # CanonicalClaim directly rather than routing it through
    # canon.extract_claim's "does this passage assert a claim?" LLM gate
    # (which exists for untrusted chunk text, not an already-a-claim
    # finding) -- an empty title is the analogous NO-CLAIM skip.
    sentence = (finding.title or "").strip()
    if not sentence:
        return
    scope = {
        str(k): str(v)
        for k, v in (finding.meta.get("scope") or {}).items()
        if v is not None
    }
    claim = CanonicalClaim(sentence=sentence, scope=scope)

    try:
        candidates = block(claim, store, embedder)
        judged = [
            (cand, judge_candidate(claim.sentence, cand, dedup_judge))
            for cand in candidates
        ]
        placement = place(claim, judged)
    except Exception:
        log.warning(
            "taproot: bridge canonicalization failed for finding ref_id=%s",
            finding.ref_id,
            exc_info=True,
        )
        return

    paper_ref_id = int(chain[-1]["ref_id"])
    paper_slug = target.get("slug") or f"ref:{paper_ref_id}"
    edge_meta = _evidence_edge_meta(
        verification, chain, slug=paper_slug, ord_=chunk_ord, claim_sentence=sentence
    )

    def _todo_fn(claim: CanonicalClaim, placement: Placement) -> None:
        _file_taproot_review_todo(
            store, claim, placement, finding_ref_id=finding.ref_id
        )

    # Trigger-1 retraction checks collected during the write and run after
    # it commits — they do Crossref HTTP and open their own connections, so
    # they must never happen inside this transaction (see
    # ``taproot.hub.attach_evidence``).
    pending_checks: list[int] = []
    hub_ref_id = None
    try:
        with conn.transaction():  # savepoint: isolate a taproot write failure
            hub_ref_id = apply_placement(
                store,
                claim,
                placement,
                paper_ref_id=paper_ref_id,
                meta=edge_meta,
                todo_fn=_todo_fn,
                set_by="chase",
                conn=conn,
                pending_checks=pending_checks,
            )
            if hub_ref_id is not None:  # None only on needs_review (no hub)
                _attach_intermediate_corroborators(
                    conn,
                    store,
                    chain=chain,
                    hub_ref_id=hub_ref_id,
                    terminal_ref_id=paper_ref_id,
                    claim_sentence=sentence,
                    pending_checks=pending_checks,
                )
                # Advisory lint memo (2026-08-27 audit — the bridge feedstock
                # is ~0.5% gate-passing, so every bridged hub arrives
                # pre-broken and review used to discover that 1,490 hubs deep):
                # a FRESH mint records the blocking lint codes its sentence
                # is born with. An attach converges onto an existing hub
                # whose sentence this finding did not write — no memo there.
                if placement.action in ("new", "new_contradicts"):
                    _memo_bridge_lint(
                        conn, store, hub_ref_id=hub_ref_id, sentence=sentence
                    )
    except Exception:
        log.warning(
            "taproot: bridge apply_placement failed for finding ref_id=%s",
            finding.ref_id,
            exc_info=True,
        )
        return

    run_retraction_checks(store, pending_checks, hub_ref_id=hub_ref_id)


def _memo_bridge_lint(
    conn: Connection,
    store: Store,
    *,
    hub_ref_id: int,
    sentence: str,
) -> None:
    """Record the blocking sentence-lint codes a bridge-minted hub is born
    with (``meta.mint_lint_at_bridge``) — advisory, never blocks the mint.

    The bridge builds the claim sentence from the finding's own title, and
    that feedstock is ~0.5% gate-passing (2026-08-27 audit: 199 of 201
    established chase-tree claims fail blocking lints), so nearly every
    bridged hub arrives already unmintable and review discovers it late.
    The memo makes the debt visible at creation: the mint-preflight view
    re-runs the same lints live, and the workbench can filter on the memo.
    Rewording here is a deliberate non-goal — the sentence is what the
    chase user asserted; remediation is the reword-sweep's job."""
    from precis.nanopub.gates import check_claim_sentence

    codes = sorted({v.message.split(":", 1)[0] for v in check_claim_sentence(sentence)})
    if not codes:
        return
    store.update_ref(hub_ref_id, meta_patch={"mint_lint_at_bridge": codes}, conn=conn)
    log.info(
        "taproot: bridge-minted hub ref_id=%s born with lint codes %s",
        hub_ref_id,
        codes,
    )


def _attach_intermediate_corroborators(
    conn: Connection,
    store: Store,
    *,
    chain: list[dict[str, Any]],
    hub_ref_id: int,
    terminal_ref_id: int,
    claim_sentence: str,
    pending_checks: list[int] | None = None,
) -> None:
    """Phase-3 W2: attach every INTERMEDIATE chain hop (every entry but
    the terminal ``chain[-1]``, which the caller already attached per W1)
    that is a live paper as a ``corroborates`` evidence edge on the same
    hub -- giving the hub a real multi-supporter set so
    :func:`~precis.taproot.seniority.derive_evidence` can actually split
    establishes vs corroborators instead of degenerating to a
    single-supporter no-op.

    Called from inside the SAME savepoint as the terminal attach (the
    caller's ``conn.transaction()``) -- one taproot write failure here
    rolls back the whole bridge write for this finding, never the
    surrounding established-flip. ``role`` is always written
    ``'corroborates'`` -- :mod:`~precis.taproot.seniority` derives
    establishes at *read* time from the ``cites`` graph; W2 never guesses
    it at write time.

    A hop is skipped, not attached, when it:

    * duplicates the terminal paper, the hub itself, or an earlier hop in
      this same chain (de-dup via ``seen`` -- ``add_link``'s own
      ``ON CONFLICT`` would no-op a repeat anyway, but skipping avoids the
      redundant write and log noise);
    * isn't a live ``kind='paper'`` ref (defensive -- the chain should
      only ever hold papers, but a finding/hub/soft-deleted ref must
      never become taproot evidence);
    * carries ``verification['supports'] == 'no'`` (NO-SUPPORT is never
      evidence, mirroring the terminal's own skip).

    A hop with no ``verification`` at all (never LLM-verified -- e.g. an
    intermediate frontier the chain grew past deterministically, or the
    initial ``cited_in`` hop) still gets attached, as a bare corroborator
    with a minimal meta (:func:`_evidence_edge_meta` called with
    ``verification=None``) -- the goal here is supporter *membership* for
    the seniority split, not a support verdict this hop never produced.
    """
    seen: set[int] = {terminal_ref_id, hub_ref_id}
    for hop in chain[:-1]:  # every hop but the terminal (chain[-1], W1)
        hop_ref_id = int(hop["ref_id"])
        if hop_ref_id in seen:
            continue
        seen.add(hop_ref_id)

        hop_ref = _fetch_ref(conn, hop_ref_id)
        if hop_ref is None or hop_ref["kind"] != "paper":
            continue  # deleted, missing, or not a paper -- never evidence

        hop_verification = hop.get("verification")
        if hop_verification and hop_verification.get("supports") == "no":
            continue  # NO-SUPPORT: never record as evidence

        hop_slug = hop_ref["slug"] or f"ref:{hop_ref_id}"
        hop_meta = _evidence_edge_meta(
            hop_verification,
            chain,
            slug=hop_slug,
            ord_=hop.get("ord"),
            claim_sentence=claim_sentence,
        )
        attach_evidence(
            store,
            hub_ref_id=hub_ref_id,
            paper_ref_id=hop_ref_id,
            role="corroborates",
            meta=hop_meta,
            set_by="chase",
            conn=conn,
            pending_checks=pending_checks,
        )


def _file_taproot_review_todo(
    store: Store,
    claim: CanonicalClaim,
    placement: Placement,
    *,
    finding_ref_id: int,
) -> None:
    """Minimal ``kind='todo'`` for a risky (``needs_review``) taproot merge
    the bridge declined to auto-apply (taproot.md open #16).

    Deliberately its own ``store.tx()``, NOT the ``conn`` the rest of
    :func:`_taproot_bridge` threads through — see that function's
    docstring. There is no hub/edge write on the ``needs_review`` path to
    stay atomic with, so filing the todo stands alone rather than riding
    the bridge's savepoint.
    """
    from precis.store.types import Tag

    title = f"taproot: review merge for finding ref_id={finding_ref_id}"
    with store.tx() as c:
        todo = store.insert_ref(
            kind="todo",
            slug=None,
            title=title[:200],
            meta={
                "source": "taproot:chase",
                "finding_ref_id": finding_ref_id,
                "claim_sentence": claim.sentence,
                "placement_reason": placement.reason,
                "candidate_hub_ref_id": placement.hub_ref_id,
            },
            conn=c,
        )
        store.add_tag(
            todo.id,
            Tag.closed(_STATUS_NAMESPACE, "open"),
            set_by="chase",
            replace_prefix=True,
            conn=c,
        )


def _stub_label(stub: dict[str, Any]) -> str:
    """Short human-usable name for a stub: best external id, else cite key."""
    identifiers = stub.get("identifiers") or {}
    for id_kind in ("doi", "arxiv", "s2"):
        if identifiers.get(id_kind):
            return str(identifiers[id_kind])
    return str(stub.get("slug") or f"ref:{stub['ref_id']}")


def _file_want_paper_todo(
    conn: Connection,
    store: Store,
    finding: FindingRow,
    hand_fetch: list[tuple[int, str]],
) -> None:
    """File the ``want-paper`` hand-fetch todo on the owner's queue
    (gr635726).

    Called from :func:`_advance_acquiring` on the
    ``dead_chain(reason=unacquirable)`` transition — the moment
    auto-fetch honestly gives up on every ``wants=`` stub, the only
    remaining way to ground the claim is a human fetching a PDF by
    hand. Riding the SAME ``conn`` as the status flip keeps the two
    atomic: either both land or neither, so the give-up can never
    commit without the ask being visible.

    The todo is tagged ``want-paper`` (one tag search lists the whole
    hand-fetch class) and ``waiting-for:<owner>`` (the park that keeps
    it out of factory dispatch; owner from
    :func:`precis.config.load_config`) — the convention documented in
    ``precis-user-queue-help``. A defensive guard skips the mint when an
    OPEN ``want-paper`` todo for this finding already exists, so a
    finding re-advanced past a recorded death and dead-chained again
    never doubles the ask. The guard must filter on ``STATUS:open``:
    a closed ask keeps its ``want-paper`` tag as history (the queue
    convention drops only ``waiting-for:``/the status, never the class
    tag), so counting every tagged todo would let an answered ask
    suppress the renewed one after the finding is manually resumed
    and gives up a second time.
    """
    existing = conn.execute(
        """
        SELECT r.ref_id FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND t.namespace = 'OPEN' AND t.value = %s
           AND (r.meta->>'finding_ref_id')::int = %s
           AND EXISTS (
                 SELECT 1 FROM ref_tags srt
                   JOIN tags st ON st.tag_id = srt.tag_id
                  WHERE srt.ref_id = r.ref_id
                    AND st.namespace = %s AND st.value = 'open'
               )
        """,
        (_WANT_PAPER_TAG, finding.ref_id, _STATUS_NAMESPACE),
    ).fetchone()
    if existing is not None:
        return

    from precis.config import load_config

    owner = load_config().owner
    claim = (finding.title or "(untitled claim)").strip()
    papers = "; ".join(label for _rid, label in hand_fetch)
    title = (
        f"Fetch by hand: {claim} — auto-fetch gave up on "
        f"{len(hand_fetch)} paper(s): {papers}"
    )
    todo = store.insert_ref(
        kind="todo",
        slug=None,
        title=title[:200],
        meta={
            "source": "chase:acquire",
            "finding_ref_id": finding.ref_id,
            "stub_ref_ids": [rid for rid, _label in hand_fetch],
        },
        conn=conn,
    )
    for tag_value in (_WANT_PAPER_TAG, f"waiting-for:{owner}"):
        conn.execute(
            "INSERT INTO ref_tags (ref_id, tag_id, set_by) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (todo.id, _upsert_tag(conn, "OPEN", tag_value), "chase"),
        )
    conn.execute(
        "INSERT INTO ref_tags (ref_id, tag_id, set_by) "
        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
        (todo.id, _upsert_tag(conn, _STATUS_NAMESPACE, "open"), "chase"),
    )
    store.add_link(
        src_ref_id=todo.id,
        dst_ref_id=finding.ref_id,
        relation="related-to",
        set_by="chase",
        conn=conn,
    )
    for stub_ref_id, _label in hand_fetch:
        store.add_link(
            src_ref_id=todo.id,
            dst_ref_id=stub_ref_id,
            relation="related-to",
            set_by="chase",
            conn=conn,
        )


# ── want-paper ask sweep (gr658507) ───────────────────────────────


def _open_want_paper_asks(conn: Connection) -> list[tuple[int, dict[str, Any]]]:
    """Live ``want-paper`` asks: ``(todo_ref_id, meta)`` pairs.

    "Live" = the queue state a person still has to answer — the ask is
    tagged ``want-paper`` and carries any non-terminal ``STATUS:``
    (``done``/``won't-do`` are history per the queue convention in
    ``precis-user-queue-help``). Hand-filed asks ride along too: they
    share the tag even without the chase mint's ``meta.stub_ref_ids``.
    """
    rows = conn.execute(
        """
        SELECT r.ref_id, r.meta
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND t.namespace = 'OPEN' AND t.value = %s
           AND EXISTS (
                 SELECT 1 FROM ref_tags srt
                   JOIN tags st ON st.tag_id = srt.tag_id
                  WHERE srt.ref_id = r.ref_id
                    AND st.namespace = %s
                    AND st.value <> ALL(%s)
               )
        """,
        (_WANT_PAPER_TAG, _STATUS_NAMESPACE, ["done", "won't-do"]),
    ).fetchall()
    return [(int(r[0]), dict(r[1] or {})) for r in rows]


def _has_body_chunks(conn: Connection, ref_id: int) -> bool:
    """True when ``ref_id`` holds at least one live body chunk.

    ``ord >= 0`` only — a metadata-only stub's synthesized card chunks
    (``ord < 0``) don't count, the same stub-vs-body distinction
    ``db_writer``/``paper_ingested`` draw.
    """
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM chunks "
        "WHERE ref_id = %s AND ord >= 0 AND retired_at IS NULL)",
        (ref_id,),
    ).fetchone()
    return bool(row[0]) if row is not None else False


def _held_paper_for_stub(conn: Connection, stub_ref_id: int) -> tuple[int, bool] | None:
    """The live ref that now holds the paper this stub wanted, if any.

    Returns ``(held_ref_id, needs_merge)``: ``needs_merge`` is True when
    the held copy is a *different* live ref and the stub should be folded
    into it (so the finding's ``awaits-evidence`` edge repoints onto the
    chunks). Resolutions, cheapest first:

    * the stub itself — ingest upgraded it in place
      (``probe_existing`` hit → same ref gains the body);
    * the ref it was superseded by — a dedup fold retired the stub
      onto a chunked survivor (``meta.superseded_by``);
    * a live ``paper`` sharing one of the stub's external identifiers
      — only legacy case-variant DOI rows can co-live (the
      ``(id_kind, id_value)`` PK plus the lowercase-on-write trigger
      forbid new ones), the same residue ``reconcile_by_doi_case``
      exists to clean;
    * for an id-less stub only, a held paper whose title matches at the
      same auto-merge gate ``reconcile_by_title_similarity`` uses
      (``similarity`` ≥ ``_TITLE_AUTO_SIM`` +
      :func:`title_merge_refusal` clean — matching year, agreeing first
      author, enough distinctive tokens). A stub carrying external ids
      asserts a distinct work, so a mere title match never auto-folds
      it — the same narrow gate dedup keeps.
    """
    row = conn.execute(
        "SELECT retired_at, meta->>'superseded_by', title, year, authors "
        "FROM refs WHERE ref_id = %s",
        (stub_ref_id,),
    ).fetchone()
    if row is None:
        return None
    retired_at, superseded_by, stub_title, stub_year, stub_authors = row
    if retired_at is not None:
        try:
            surv_id = int(superseded_by)
        except (TypeError, ValueError):
            return None
        live = conn.execute(
            "SELECT 1 FROM refs WHERE ref_id = %s AND retired_at IS NULL",
            (surv_id,),
        ).fetchone()
        if live is not None and _has_body_chunks(conn, surv_id):
            return surv_id, False
        return None
    if _has_body_chunks(conn, stub_ref_id):
        return stub_ref_id, False

    from precis.ingest.dedup import (
        _MIGRATABLE_ID_KINDS,
        _TITLE_AUTO_SIM,
        _TITLE_REVIEW_SIM,
    )

    twin = conn.execute(
        """
        SELECT r2.ref_id
          FROM ref_identifiers i1
          JOIN ref_identifiers i2
            ON i2.id_kind = i1.id_kind
           AND lower(i2.id_value) = lower(i1.id_value)
          JOIN refs r2 ON r2.ref_id = i2.ref_id
         WHERE i1.ref_id = %s
           AND i1.id_kind = ANY(%s)
           AND r2.ref_id <> %s
           AND r2.kind = 'paper'
           AND r2.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM chunks c
                  WHERE c.ref_id = r2.ref_id
                    AND c.ord >= 0 AND c.retired_at IS NULL
               )
         ORDER BY r2.ref_id
         LIMIT 1
        """,
        (stub_ref_id, list(_MIGRATABLE_ID_KINDS), stub_ref_id),
    ).fetchone()
    if twin is not None:
        return int(twin[0]), True

    # Title match — id-less stubs only, per dedup's own narrow gate.
    if not stub_title:
        return None
    has_id = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM ref_identifiers "
        "WHERE ref_id = %s AND id_kind = ANY(%s))",
        (stub_ref_id, list(_MIGRATABLE_ID_KINDS)),
    ).fetchone()
    if has_id is None or has_id[0]:
        return None
    cand = conn.execute(
        """
        SELECT r2.ref_id, r2.title, r2.year, r2.authors,
               similarity(r2.title, %s) AS sim
          FROM refs r2
         WHERE r2.kind = 'paper' AND r2.retired_at IS NULL
           AND r2.pdf_sha256 IS NOT NULL AND r2.title IS NOT NULL
           AND r2.ref_id <> %s
           AND similarity(r2.title, %s) >= %s
           AND EXISTS (
                 SELECT 1 FROM chunks c
                  WHERE c.ref_id = r2.ref_id
                    AND c.ord >= 0 AND c.retired_at IS NULL
               )
         ORDER BY sim DESC, r2.ref_id
         LIMIT 1
        """,
        (stub_title, stub_ref_id, stub_title, _TITLE_REVIEW_SIM),
    ).fetchone()
    if cand is None or float(cand[4]) < _TITLE_AUTO_SIM:
        return None
    from precis.utils.title_merge import title_merge_refusal

    if (
        title_merge_refusal(
            stub_title,
            stub_year,
            stub_authors,
            cand[1],
            cand[2],
            cand[3],
        )
        is not None
    ):
        return None
    return int(cand[0]), True


def _close_want_paper_ask(
    conn: Connection,
    store: Store,
    todo_id: int,
    meta: dict[str, Any],
) -> bool:
    """Close one satisfied ``want-paper`` ask + revive its finding.

    True when the ask was closed (the caller commits). "Satisfied" =
    at least one wanted paper now resolves to a live ref with body
    chunks (:func:`_held_paper_for_stub`) — one landed paper is all
    the acquiring arm needs to ground the claim, so the whole ask
    closes; a finding that still can't ground re-dies and re-files a
    fresh ask on its own.

    Two side effects ride the same transaction:

    * a live stub whose paper landed under a *different* ref is folded
      into that held twin via :func:`~precis.ingest.dedup.merge_duplicate`
      — it IS a duplicate (shared external id), and the fold repoints
      the finding's ``awaits-evidence`` edge onto the chunks. Without
      it a revived finding would re-poll the dead stub and die again;
    * the named finding flips ``dead_chain`` → ``acquiring`` (only
      when its recorded death was ``unacquirable`` — the ask exists
      because the give-up filed it, but the gate keeps a hand-tagged
      ask from resurrecting a finding dead for another reason).
    """
    stub_ids: list[int] = []
    for raw in meta.get("stub_ref_ids") or []:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            continue
        if sid not in stub_ids:
            stub_ids.append(sid)
    try:
        raw_fid = meta.get("finding_ref_id")
        finding_id = int(raw_fid) if raw_fid is not None else None
    except (TypeError, ValueError):
        finding_id = None

    # Hand-filed asks carry no meta.stub_ref_ids — the convention's
    # related-to links to the wanted paper/finding are the fallback.
    for dst, kind in conn.execute(
        """
        SELECT l.dst_ref_id, r.kind
          FROM links l JOIN refs r ON r.ref_id = l.dst_ref_id
         WHERE l.src_ref_id = %s AND l.relation = 'related-to'
           AND r.kind IN ('paper', 'finding')
        """,
        (todo_id,),
    ).fetchall():
        if kind == "paper" and int(dst) not in stub_ids:
            stub_ids.append(int(dst))
        elif kind == "finding" and finding_id is None:
            finding_id = int(dst)

    held = [
        (sid, hid, needs_merge)
        for sid in stub_ids
        if (hit := _held_paper_for_stub(conn, sid)) is not None
        for hid, needs_merge in (hit,)
    ]
    if not held:
        return False

    from precis.ingest.dedup import merge_duplicate
    from precis.store.types import ChunkInsert, Tag

    for sid, hid, needs_merge in held:
        if not needs_merge:
            continue
        live = conn.execute(
            "SELECT 1 FROM refs WHERE ref_id = %s AND retired_at IS NULL",
            (sid,),
        ).fetchone()
        if live is not None:
            merge_duplicate(
                store,
                survivor_ref_id=hid,
                duplicate_ref_id=sid,
                source=_SOURCE,
                reason="want-paper satisfied: paper already held (gr658507)",
                conn=conn,
            )

    revived = False
    if finding_id is not None:
        frow = conn.execute(
            """
            SELECT (SELECT st.value FROM ref_tags srt
                      JOIN tags st ON st.tag_id = srt.tag_id
                     WHERE srt.ref_id = r.ref_id
                       AND st.namespace = %s
                     ORDER BY srt.created_at DESC LIMIT 1) AS status,
                   r.meta->>'dead_reason'
              FROM refs r WHERE r.ref_id = %s AND r.retired_at IS NULL
            """,
            (_STATUS_NAMESPACE, finding_id),
        ).fetchone()
        if frow is not None and frow[0] == _DEAD_CHAIN and frow[1] == _UNACQUIRABLE:
            _set_status(conn, finding_id, _ACQUIRING)
            revived = True
            store.append_event(
                finding_id,
                source=_SOURCE,
                event="revived",
                payload={
                    "ask_ref_id": todo_id,
                    "held_ref_ids": [hid for _sid, hid, _m in held],
                    "via": "want-paper sweep (gr658507)",
                },
                conn=conn,
            )

    store.add_tag(
        todo_id,
        Tag.closed(_STATUS_NAMESPACE, "done"),
        set_by="chase",
        replace_prefix=True,
        conn=conn,
    )
    # The queue convention records the answer as a comment — mirror
    # ``_comment_timeline._insert_next``'s ord rule inline so the comment
    # commits in this same tx.
    from precis import principal

    labels = ", ".join(f"pa{hid}" for _sid, hid, _m in held)
    note = (
        f"auto-resolved: {labels} ingested — the want-paper ask is "
        "satisfied (chase sweep, gr658507)"
    )
    if revived:
        note += f"; finding fi{finding_id} is back to acquiring"
    row = conn.execute(
        "SELECT COALESCE(MAX(ord), 0) + 1 FROM chunks WHERE ref_id = %s AND ord >= 0",
        (todo_id,),
    ).fetchone()
    next_ord = int(row[0]) if row is not None else 1
    store.chunks.insert_chunks(
        todo_id,
        [
            ChunkInsert(
                ord=next_ord,
                text=note,
                meta={
                    "chunk_kind": "todo_comment",
                    "principal": principal.current(),
                },
            )
        ],
        conn=conn,
    )
    store.append_event(
        todo_id,
        source=_SOURCE,
        event="want-paper-satisfied",
        payload={
            "finding_ref_id": finding_id,
            "held_ref_ids": [hid for _sid, hid, _m in held],
            "finding_revived": revived,
        },
        conn=conn,
    )
    return True


def _sweep_want_paper_asks(store: Store) -> int:
    """Auto-close ``want-paper`` asks whose paper has landed (gr658507).

    Runs at the head of every :func:`run_finding_chase_pass`. Each ask
    is processed in its own transaction — one bad row can't poison the
    sweep, mirroring the per-finding loop below. Returns the number of
    asks closed.
    """
    with store.pool.connection() as conn:
        asks = _open_want_paper_asks(conn)
    closed = 0
    for todo_id, meta in asks:
        try:
            with store.pool.connection() as conn:
                if _close_want_paper_ask(conn, store, todo_id, meta):
                    conn.commit()
                    closed += 1
        except Exception:  # pragma: no cover — defensive
            log.warning(
                "chase: want-paper sweep failed on todo id=%d",
                todo_id,
                exc_info=True,
            )
    return closed


def _clear_dead_reason(conn: Connection, finding_ref_id: int) -> None:
    """Drop a stale ``meta.dead_reason`` on a transition to a live status.

    ``dead_reason`` is only meaningful while ``STATUS:dead_chain`` holds.
    A finding that re-advances past a recorded death — a concurrent
    claim read ``STATUS:tracing`` before the dead commit landed
    (gr510556: fi509645 died ``no_resolvable_cite`` then established 79 s
    later, keeping the stale reason) — must not keep reporting a death
    it survived.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - 'dead_reason' "
        "WHERE ref_id = %s AND meta ? 'dead_reason'",
        (finding_ref_id,),
    )


def _set_status(
    conn: Connection,
    finding_ref_id: int,
    value: str,
    *,
    reason: str | None = None,
) -> None:
    """Replace the STATUS tag and (optionally) record a dead-chain reason."""
    from precis.store.types import Tag

    # Need a store handle for tags; this module is called with one
    # via advance_finding but _set_status is a leaf helper so we
    # inline the SQL to avoid threading store through.
    # Drop the existing STATUS tag first (replace_prefix doesn't run
    # over a raw conn).
    conn.execute(
        """
        DELETE FROM ref_tags
         USING tags
         WHERE ref_tags.tag_id = tags.tag_id
           AND ref_tags.ref_id = %s
           AND tags.namespace = %s
        """,
        (finding_ref_id, _STATUS_NAMESPACE),
    )
    # Look up (or first-insert) the new tag and link it — no UPDATE on the
    # shared tag row (gr537784, see _upsert_tag).
    conn.execute(
        "INSERT INTO ref_tags (ref_id, tag_id, set_by) "
        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
        (finding_ref_id, _upsert_tag(conn, _STATUS_NAMESPACE, value), "chase"),
    )
    if reason:
        conn.execute(
            "UPDATE refs SET meta = meta || %s, updated_at = now() WHERE ref_id = %s",
            (Jsonb({"dead_reason": reason}), finding_ref_id),
        )
    elif value != _DEAD_CHAIN:
        _clear_dead_reason(conn, finding_ref_id)
    if value == _DEAD_CHAIN:
        _release_dead_waiters(conn, finding_ref_id)
    # Tag is imported above for type-checker visibility; the SQL
    # path above doesn't use it directly but keeps the symbol
    # available for future refactors that route via store.add_tag.
    _ = Tag


def _release_dead_waiters(conn: Connection, finding_ref_id: int) -> None:
    """A ``dead_chain`` finding can never satisfy a wait — swap each
    waiting todo's ``waiting-for:finding-<id>`` park tag for a
    ``waited-dead:finding-<id>`` marker in the same transaction as the
    status flip. ``waiting-for`` is a dispatch park tag, so the swap
    re-admits the leaf to dispatch with the reason legible instead of
    leaving nursery's long-wait detector firing on the dead pairing
    forever (gr267319). Other park tags (ask-user / halt /
    child-failed) have their own release semantics and are not touched."""
    wait_value = f"waiting-for:finding-{finding_ref_id}"
    rows = conn.execute(
        """
        SELECT rt.ref_id FROM ref_tags rt
          JOIN tags t ON t.tag_id = rt.tag_id
          JOIN refs r ON r.ref_id = rt.ref_id
         WHERE t.namespace = 'OPEN' AND t.value = %s AND r.kind = 'todo'
        """,
        (wait_value,),
    ).fetchall()
    if not rows:
        return
    dead_tag_id = _upsert_tag(conn, "OPEN", f"waited-dead:finding-{finding_ref_id}")
    for (todo_id,) in rows:
        conn.execute(
            """
            DELETE FROM ref_tags USING tags
             WHERE ref_tags.tag_id = tags.tag_id AND ref_tags.ref_id = %s
               AND tags.namespace = 'OPEN' AND tags.value = %s
            """,
            (todo_id, wait_value),
        )
        conn.execute(
            "INSERT INTO ref_tags (ref_id, tag_id, set_by) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (todo_id, dead_tag_id, "chase"),
        )
        conn.execute(
            "INSERT INTO ref_events (ref_id, source, event, payload) "
            "VALUES (%s, %s, %s, %s)",
            (
                todo_id,
                "chase",
                "wait-released-dead",
                Jsonb({"finding_ref_id": finding_ref_id}),
            ),
        )


# LLM hooks (``_verify_support_with_caveats``,
# ``_disambiguate_candidates``, ``_locate_chunk_in_target``) and their
# prompts moved to ``precis.workers._chase_llm`` 2026-06-05. They are
# imported at the top of this file so the call-site in
# ``advance_finding`` is unchanged. The default-off contract is
# preserved: the hooks only execute when ``with_llm=True`` (or
# ``PRECIS_CHASE_LLM=1``) reaches the call site.


__all__ = [
    "FindingRow",
    "PassResult",
    "advance_finding",
    "claim_tracing_findings",
    "load_s2_citation_graph",
    "run_finding_chase_pass",
]
